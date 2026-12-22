"""TEMPORARY: run the weekly ETF calculation on the branch. Attempt 2."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import etf
sys.exit(etf.main())
