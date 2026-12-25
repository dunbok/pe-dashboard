"""Temporary: work out one new fund and add it to the saved figures."""
import json, sys
sys.path.insert(0, ".")
from src import etf
new = etf.refresh(["SOXX"])
calc = json.loads(etf.CALC_FILE.read_text(encoding="utf-8"))
calc["funds"].update(new["funds"])
etf.CALC_FILE.write_text(json.dumps(calc, indent=1), encoding="utf-8")
print(new["ref_date"], calc["ref_date"])
