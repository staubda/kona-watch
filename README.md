# Kona watch

Nightly search for a used 2024–2025 Hyundai Kona Electric (SEL up to $25,000, Limited up to $29,000, under 30,000 miles, dark interior), local to Corte Madera, CA or anywhere in the US.

Each night at about 5:13 PM Pacific, GitHub Actions:

1. Loads Autotrader (nationwide), CarMax and Carvana in a headless Chrome browser.
2. Keeps cars that match `config.json`.
3. Looks for each car's VIN on the selling dealer's own website.
4. Compares with earlier runs (`data/state.json`) to spot new cars, price drops and cars that disappeared.
5. Opens a GitHub issue with the report (you get it as a notification email) and saves `report.md`.

Change the search in `config.json`. Run it by hand from the **Actions** tab → **Kona watch** → **Run workflow**.

`debug/last_run.json` records what each page returned, for troubleshooting.
