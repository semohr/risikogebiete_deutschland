import json
import logging
from datetime import date, timedelta

import h5py
import numpy as np
import pandas as pd

from rki_data import load_rki_data

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
)

# Load data
rki_data = load_rki_data()

# Load population data
population = pd.read_csv(
    "../data/population_rki_age_groups.csv",
    encoding="cp1252",
)
population = population.dropna()
population["ags"] = population["ags"].astype(int)
pop_rki_aligned = population.set_index(["ags", "Region", "NUTS3"])

# Placeholder for unknown data, fyi: we are not using it
pop_rki_aligned["unbekannt"] = pop_rki_aligned.sum(axis=1) * 0.01  # 1% not known
pop_rki_aligned["total"] = pop_rki_aligned.sum(axis=1)


# Get raw data
data_rki = rki_data

# Last date in dataset, and the 16 week window that gets published
date = rki_data["date"].max()
end = date.today()
# Full days only, so the published window does not depend on the time the
# workflow happens to run at
begin = (end - timedelta(days=7 * 16)).normalize()

# Keep one extra week so the rolling sum at the window start is complete. RKI
# publishes no rows for days without reported cases, so the dates have to come
# from a calendar range instead of the data; otherwise a gap right before the
# window would leave the first published days without a full week of history.
index = pd.date_range(begin - pd.Timedelta(days=6), date)
window = data_rki[data_rki["date"] >= index[0]]

data_rki = window.set_index(
    [
        "IdLandkreis",
        "Altersgruppe",
        "date",
    ]
)
data_rki = data_rki.groupby(
    [
        "IdLandkreis",
        "Altersgruppe",
        "date",
    ]
)["confirmed"].sum()
# Add the regions and age groups without cases in the window, otherwise they
# would vanish from the published index instead of showing up with zero cases.
pairs = (
    rki_data[["IdLandkreis", "Altersgruppe"]]
    .drop_duplicates()
    .sort_values(["IdLandkreis", "Altersgruppe"])
)
data_rki = data_rki.reindex(
    pd.MultiIndex.from_arrays(
        [
            np.repeat(pairs["IdLandkreis"].to_numpy(), len(index)),
            np.repeat(pairs["Altersgruppe"].to_numpy(), len(index)),
            np.tile(index.to_numpy(), len(pairs)),
        ],
        names=["IdLandkreis", "Altersgruppe", "date"],
    ),
    fill_value=0,
)

# The rolling sum has to run per region and age group. Rolling over the whole
# frame treats every row as one sequence: the first days of a group would mix
# in the cases of the previous one and the first six rows would stay NaN.
# groupby().rolling() puts the group keys in front of the index, drop them.
cases_7_day_sum = data_rki.groupby(
    level=["IdLandkreis", "Altersgruppe"], group_keys=False
).rolling(7).sum()
cases_7_day_sum.index = cases_7_day_sum.index.droplevel([0, 1])


""" Some strange exceptions
- Add all landkreise for berlin together
- Add total cases columns
"""
berlin_ags = [
    11001,
    11002,
    11003,
    11004,
    11005,
    11006,
    11007,
    11008,
    11009,
    11010,
    11011,
    11012,
]
berlin = cases_7_day_sum.loc[berlin_ags, :, :].groupby(["date", "Altersgruppe"]).sum()
berlin = berlin.reset_index()
berlin["IdLandkreis"] = 11000
berlin_total = berlin.groupby(["date", "IdLandkreis"]).sum().reset_index()
berlin_total["Altersgruppe"] = "total"

total = cases_7_day_sum.groupby(["date", "IdLandkreis"]).sum()
total = total.reset_index()
total["Altersgruppe"] = "total"
total = pd.concat([total, berlin_total])

cases = cases_7_day_sum.reset_index()
cases = pd.concat([cases, berlin, total])

for id in berlin_ags:
    cases = cases[cases["IdLandkreis"] != id]

cases = cases.set_index(["date", "IdLandkreis", "Altersgruppe"])
cases = cases.sort_index()

""" # Calculate age dependent incidence
For efficiency reasons we use apply and groupby here, iterating all rows
would take forever
"""


def map_func(a):
    # Get age group and landkreisid from index
    ags = a.index[0][1]
    age_group = a.index[0][2]
    if ags == 2000:
        ags = 2
    # calc incidence per 100000
    return a / pop_rki_aligned.xs(ags, level="ags")[age_group].iloc[0] * 100000


data = cases.groupby(["IdLandkreis", "Altersgruppe"], group_keys=False).apply(
    func=map_func
)  # Apply function onto each row

data = data.rename(columns={"confirmed": "inzidenz"})
data["weekly_cases"] = cases["confirmed"]
data = data.sort_index()

""" Select last 16 weeks
"""
data = data.loc[begin:end, :, :]


""" write as compressed hdf5
"""
data = data.reset_index()
data["date"] = (data["date"] - pd.Timestamp("1970-01-01")) // pd.Timedelta("1s")
data["weekly_cases"] = data["weekly_cases"].astype(int)

index = {
    x: dict(zip(map(int, data[x].unique()), range(len(data[x].unique()))))
    for x in ("date", "IdLandkreis")
}
index["Altersgruppe"] = dict(
    zip(
        map(str, data["Altersgruppe"].unique()),
        range(len(data["Altersgruppe"].unique())),
    )
)

cases = np.full(
    (len(index["date"]), len(index["IdLandkreis"]), len(index["Altersgruppe"])), -1
)
incidence = np.full(
    (len(index["date"]), len(index["IdLandkreis"]), len(index["Altersgruppe"])), -1.0
)


def map_index(column, mapping):
    return data[column].map(mapping).to_numpy(dtype=int)


rows = (
    map_index("date", index["date"]),
    map_index("IdLandkreis", index["IdLandkreis"]),
    map_index("Altersgruppe", index["Altersgruppe"]),
)
cases[rows] = data["weekly_cases"].to_numpy()
incidence[rows] = data["inzidenz"].to_numpy()

with h5py.File("../data/timeseries_nd.hdf5", "w") as f:
    f.create_dataset(
        f"data/incidence", data=incidence, compression="gzip", compression_opts=9
    )
    f.create_dataset(
        f"data/weekly_cases", data=cases, compression="gzip", compression_opts=9
    )

with open("../data/array_index.json", "w") as f:
    f.write(json.dumps(index))
