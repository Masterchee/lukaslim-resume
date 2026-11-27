"""Generate a realistic Singapore kopitiam/cafe sales export for testing Lukas Insights.

Writes sample_sales.csv and sample_sales.xlsx next to this script.
Deliberately messy in places (S$ prefixes, thousands separators, blank rows, a few bad amounts)
so the cleaning step gets exercised.
"""
import random
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

random.seed(42)
HERE = Path(__file__).parent

MENU = [  # item, category, price, base daily qty
    ("Kopi", "Drinks", 1.80, 60), ("Teh", "Drinks", 1.80, 45), ("Milo Dinosaur", "Drinks", 3.50, 18),
    ("Iced Lemon Tea", "Drinks", 2.50, 22), ("Kaya Toast Set", "Breakfast", 5.20, 35),
    ("Half-boiled Eggs", "Breakfast", 2.00, 20), ("Nasi Lemak", "Mains", 6.50, 28),
    ("Mee Goreng", "Mains", 6.00, 16), ("Chicken Rice", "Mains", 5.50, 30), ("Laksa", "Mains", 7.00, 12),
    ("Roti Prata", "Breakfast", 3.00, 25), ("Curry Puff", "Snacks", 1.90, 15),
]
OUTLETS = {"Tampines": 1.0, "Jurong East": 0.75}
WEEKDAY_FACTOR = [0.85, 0.8, 0.85, 0.9, 1.05, 1.35, 1.25]  # Mon..Sun

rows = []
start = date(2026, 1, 1)
for d in range(120):
    day = start + timedelta(days=d)
    growth = 1 + d * 0.002  # gentle upward trend
    for outlet, size in OUTLETS.items():
        if outlet == "Jurong East" and day.weekday() == 0:
            continue  # closed on Mondays
        for item, cat, price, base in MENU:
            qty = max(0, round(random.gauss(base * size * WEEKDAY_FACTOR[day.weekday()] * growth, base * 0.15)))
            if item == "Laksa" and day >= date(2026, 3, 15):
                qty = round(qty * 0.5)  # a weak item for the AI to notice
            if qty == 0:
                continue
            amount = round(qty * price, 2)
            rows.append({
                "Date": day.strftime("%d/%m/%Y"),
                "Outlet": outlet,
                "Category": cat,
                "Item": item,
                "Qty": qty,
                "Unit Price": f"S${price:.2f}",
                "Amount": f"S${amount:,.2f}",
            })

df = pd.DataFrame(rows)
for i in random.sample(range(len(df)), 6):
    df.loc[i, "Amount"] = "N/A"  # bad values the cleaner should skip
blank = pd.DataFrame([{c: "" for c in df.columns}] * 3)
df = pd.concat([df.iloc[:500], blank, df.iloc[500:]], ignore_index=True)

df.to_csv(HERE / "sample_sales.csv", index=False)
df.to_excel(HERE / "sample_sales.xlsx", index=False)
print(f"Wrote {len(df)} rows to sample_sales.csv and sample_sales.xlsx")
