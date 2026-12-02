import argparse, os
import pandas as pd
import numpy as np

ELEMENTS = {
    "Area harvested": ("area_harvested_ha", "ha"),
    "Production": ("production_t", "t"),
    "Yield": ("yield_kg_per_ha", "kg/ha"),
}
MIN_YEARS = 36      # lecture minimum number of time periods (slide 112)
TOP_N = 10          # number of largest crops to highlight


def main():
    project_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    raw_data_dir = os.path.join(project_dir, "raw_data")
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "raw_csv", nargs="?",
        help="raw FAOSTAT CSV (auto-detected if exactly one CSV is in raw_data/ or the project root)",
    )
    ap.add_argument("--out", default=os.path.join(project_dir, "results"))
    args = ap.parse_args()
    if args.raw_csv is None:
        search_dir = raw_data_dir if os.path.isdir(raw_data_dir) else project_dir
        candidates = [
            os.path.join(search_dir, name)
            for name in os.listdir(search_dir)
            if name.lower().endswith(".csv")
            and os.path.isfile(os.path.join(search_dir, name))
        ]
        if not candidates and search_dir != project_dir:
            candidates = [
                os.path.join(project_dir, name)
                for name in os.listdir(project_dir)
                if name.lower().endswith(".csv")
                and os.path.isfile(os.path.join(project_dir, name))
            ]
        if len(candidates) != 1:
            ap.error(
                f"raw_csv is required unless exactly one CSV is in {raw_data_dir} "
                f"or {project_dir} "
                f"(found {len(candidates)})"
            )
        args.raw_csv = candidates[0]
    os.makedirs(args.out, exist_ok=True)

    log = []
    def step(name, action, rows_in, rows_out, note=""):
        log.append({"step": name, "action": action, "rows_in": rows_in,
                    "rows_out": rows_out, "rows_removed": rows_in - rows_out,
                    "note": note})

    # 1. load -----------------------------------------------------------
    raw = pd.read_csv(args.raw_csv, dtype={"Item Code (CPC)": str})
    n_raw = len(raw)
    step("01 load", "Read raw FAOSTAT file unchanged", n_raw, n_raw,
         f"{raw.shape[1]} columns; years {raw['Year'].min()} to {raw['Year'].max()}")

    # 2. integrity checks (no rows changed) -----------------------------
    dup = raw.duplicated(["Item Code (CPC)", "Element Code", "Year"]).sum()
    step("02 check", "Duplicate rows on item, element and year", n_raw, n_raw,
         f"{dup} duplicates found")
    assert dup == 0, "duplicate item/element/year rows found"
    same_year = bool((raw["Year Code"] == raw["Year"]).all())
    step("03 check", "Year Code equals Year in every row", n_raw, n_raw, str(same_year))
    step("04 check", "Constant or empty columns dropped from the clean table", n_raw, n_raw,
         "Domain Code, Domain, Area Code (M49), Area (single value 'Ghana'), Note (all empty), "
         "Year Code (same as Year), Element Code, Unit")

    # 3. keep crops only ------------------------------------------------
    crop_items = set(raw.loc[raw["Element"] == "Area harvested", "Item Code (CPC)"])
    crops = raw[raw["Item Code (CPC)"].isin(crop_items)].copy()
    step("05 filter", "Keep items that have an Area harvested record", n_raw, len(crops),
         f"{len(crop_items)} crop items kept; others removed (livestock, oils, hides, sugar, etc.)")

    # 4. keep three elements --------------------------------------------
    before = len(crops)
    crops = crops[crops["Element"].isin(ELEMENTS)].copy()
    step("06 filter", "Keep Area harvested, Production and Yield only", before, len(crops),
         "Other elements (for example yield per carcass weight) belong to non-crop items")
    for el, (_, unit) in ELEMENTS.items():
        units = set(crops.loc[crops["Element"] == el, "Unit"])
        assert units == {unit}, f"unexpected unit for {el}: {units}"
    step("07 check", "One unit per element", len(crops), len(crops),
         "Area harvested = ha; Production = t; Yield = kg/ha")

    missing_long = int(crops["Value"].isna().sum())
    step("08 check", "Missing values in the crop rows", len(crops), len(crops),
         f"{missing_long} rows with no value; all carry the flag "
         f"{sorted(crops.loc[crops['Value'].isna(), 'Flag'].unique())}; kept, not filled")

    # 5. reshape to one row per crop and year ----------------------------
    idx = ["Item Code (CPC)", "Item", "Year"]
    vals = crops.pivot(index=idx, columns="Element", values="Value")
    flgs = crops.pivot(index=idx, columns="Element", values="Flag")
    wide = pd.DataFrame(index=vals.index)
    for el, (name, _) in ELEMENTS.items():
        wide[name] = vals[el]
    for el, (name, _) in ELEMENTS.items():
        wide["flag_" + name.split("_")[0]] = flgs[el]
    wide = wide.reset_index().rename(columns={
        "Item Code (CPC)": "item_code_cpc", "Item": "crop", "Year": "year"})
    step("09 reshape", "One row per crop and year (long to wide)", len(crops), len(wide),
         "Reshaping changes row count by design; no value changed")

    # 6. derived columns -------------------------------------------------
    w = wide
    w["complete_triplet"] = w[["area_harvested_ha", "production_t", "yield_kg_per_ha"]].notna().all(axis=1)
    area_ok = w["area_harvested_ha"] > 0
    w["yield_check_kg_per_ha"] = np.where(area_ok, w["production_t"] / w["area_harvested_ha"] * 1000, np.nan)
    w["yield_rel_diff"] = (w["yield_kg_per_ha"] - w["yield_check_kg_per_ha"]).abs() / w["yield_check_kg_per_ha"]
    w["yield_mismatch_gt1pct"] = w["yield_rel_diff"] > 0.01
    w["all_official"] = (w[["flag_area", "flag_production", "flag_yield"]] == "A").all(axis=1)
    step("10 derive", "Add complete_triplet, yield check and all_official columns", len(w), len(w),
         f"{int(w['complete_triplet'].sum())} complete rows; "
         f"{int(w['yield_mismatch_gt1pct'].sum())} rows where yield differs from production/area by more than 1%")

    # 7. selection rule ---------------------------------------------------
    yrs = w.groupby("crop")["production_t"].count().rename("years_with_production")
    w = w.merge(yrs, left_on="crop", right_index=True)
    w["eligible_36y"] = w["years_with_production"] >= MIN_YEARS
    mean_prod = w[w["eligible_36y"]].groupby("crop")["production_t"].mean().sort_values(ascending=False)
    top = list(mean_prod.head(TOP_N).index)
    w["top10_by_mean_production"] = w["crop"].isin(top)
    step("11 rule", f"Flag crops with at least {MIN_YEARS} years of production values",
         len(w), len(w),
         f"{w.loc[w.eligible_36y, 'crop'].nunique()} of {w['crop'].nunique()} crops eligible; "
         f"top {TOP_N}: " + "; ".join(top))

    w = w.sort_values(["crop", "year"]).reset_index(drop=True)
    w.to_csv(os.path.join(args.out, "faostat_ghana_crops_clean.csv"), index=False)
    step("12 write", "Write faostat_ghana_crops_clean.csv", len(w), len(w), "Final cleaned table")

    # 8. data dictionary ----------------------------------------------------
    meaning = {
        "item_code_cpc": ("text", "", "FAO Central Product Classification code of the crop"),
        "crop": ("text", "", "Crop name as given by FAOSTAT"),
        "year": ("integer", "calendar year", "Year of the record"),
        "area_harvested_ha": ("number", "ha", "Area harvested. Excludes ruined area after harvest"),
        "production_t": ("number", "t", "Quantity produced"),
        "yield_kg_per_ha": ("number", "kg/ha", "Yield as reported by FAOSTAT"),
        "flag_area": ("category", "", "FAO flag for area: A official, E estimated, I imputed by a receiving agency, X external organisation, M missing (data cannot exist)"),
        "flag_production": ("category", "", "FAO flag for production, same codes as flag_area"),
        "flag_yield": ("category", "", "FAO flag for yield, same codes as flag_area"),
        "complete_triplet": ("true/false", "", "True when area, production and yield all have a value"),
        "yield_check_kg_per_ha": ("number", "kg/ha", "Production divided by area, times 1000. Our check, not an FAO field"),
        "yield_rel_diff": ("number", "ratio", "Absolute relative difference between reported yield and yield_check"),
        "yield_mismatch_gt1pct": ("true/false", "", "True when reported yield differs from the check by more than 1%"),
        "all_official": ("true/false", "", "True when all three flags are A (official)"),
        "years_with_production": ("integer", "years", "Number of years with a production value for this crop"),
        "eligible_36y": ("true/false", "", f"True when the crop has at least {MIN_YEARS} years of production values (selection rule)"),
        "top10_by_mean_production": ("true/false", "", f"True for the {TOP_N} eligible crops with the largest mean annual production"),
    }
    rows = []
    for col in w.columns:
        typ, unit, desc = meaning[col]
        miss = int(w[col].isna().sum())
        rows.append({"field": col, "type": typ, "unit": unit,
                     "time_coverage": f"{w['year'].min()} to {w['year'].max()}",
                     "missing_count": miss,
                     "missing_percent": round(100 * miss / len(w), 2),
                     "meaning": desc})
    pd.DataFrame(rows).to_csv(os.path.join(args.out, "data_dictionary.csv"), index=False)
    pd.DataFrame(log).to_csv(os.path.join(args.out, "cleaning_log.csv"), index=False)

    print("raw rows:", n_raw, "| crop-year rows:", len(w), "| crops:", w["crop"].nunique())
    print("complete rows:", int(w["complete_triplet"].sum()))
    print("eligible crops:", w.loc[w.eligible_36y, "crop"].nunique())
    print("top ten:", top)

if __name__ == "__main__":
    main()
