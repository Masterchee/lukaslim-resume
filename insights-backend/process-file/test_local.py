"""Run the real cleaning + analysis code on the sample files, with a fake Bedrock client.

    python test_local.py
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import lambda_function as lf  # noqa: E402

SAMPLES = HERE.parent / "samples"


class FakeBedrock:
    def converse(self, **kwargs):
        prompt = kwargs["messages"][0]["content"][0]["text"]
        assert "Write exactly 5 insights" in prompt
        reply = '{"headline": "Test headline", "insights": ["a", "b", "c", "d", "e"]}'
        return {"output": {"message": {"content": [{"text": reply}]}}, "usage": {"inputTokens": len(prompt) // 4}}


def run(path: Path):
    data = path.read_bytes()
    df, quality = lf.clean(lf.read_table(data, path.suffix.lstrip(".")))
    result = lf.analyse(df)
    result["summary"] = lf.ai_summary(result["stats"], FakeBedrock(), "fake-model")
    json.dumps(result)  # must be JSON serialisable

    s = result["stats"]
    assert quality["columns_detected"] == {"date": "Date", "item": "Item", "quantity": "Qty", "amount": "Amount",
                                           "price": "Unit Price", "outlet": "Outlet", "category": "Category"}, quality
    assert quality["rows_skipped"] == 6, quality  # the 6 'N/A' amounts (blank rows are dropped on read)
    assert s["period"] == {"start": "2026-01-01", "end": "2026-04-30", "days": 120}, s["period"]
    assert s["top_items"][0]["item"] == "Chicken Rice" or s["top_items"][0]["revenue"] > 0
    assert max(s["weekday_avg_revenue"], key=s["weekday_avg_revenue"].get) == "Saturday"
    assert set(s["revenue_by_outlet"]) == {"Tampines", "Jurong East"}
    assert len(result["charts"]) == 4 and len(result["charts"][0]["labels"]) == 120
    assert result["summary"]["insights"] == ["a", "b", "c", "d", "e"]
    print(f"PASS {path.name}: {quality['rows_used']} rows, revenue S${s['totals']['revenue']:,.2f}, "
          f"top item {s['top_items'][0]['item']}, prompt ~{result['summary']['usage']['inputTokens']} tokens")


def test_edge_cases():
    import pandas as pd
    assert lf.to_number(pd.Series(["", "abc"])).isna().all()
    nums = lf.to_number(pd.Series(["S$1,234.50", "(12.00)", "-3"])).tolist()
    assert nums == [1234.5, -12.0, -3.0], nums
    assert lf.detect_columns(["Order Date", "Product Name", "Total Qty", "Net Sales"]) == {
        "date": "Order Date", "item": "Product Name", "quantity": "Total Qty", "amount": "Net Sales"}
    # price x qty fallback when there is no amount column
    df = pd.DataFrame({"Date": ["01/02/2026", "02/02/2026"], "Item": ["A", "B"], "Qty": ["2", "3"], "Price": ["1.50", "2"]})
    cleaned, _ = lf.clean(df)
    assert cleaned["amount"].tolist() == [3.0, 6.0]
    assert lf.clean(df)[0]["date"].iloc[0].month == 2  # day-first dates
    for bad, msg in [(pd.DataFrame({"Item": ["A"], "Amount": ["1"]}), "date column"),
                     (pd.DataFrame({"Date": ["01/01/2026"], "Item": ["A"]}), "amount column")]:
        try:
            lf.clean(bad)
            raise AssertionError("expected UserFacingError")
        except lf.UserFacingError as e:
            assert msg in str(e)
    assert lf.parse_summary("Sure!\n1. one\n2. two")["insights"] == ["one", "two"]
    assert lf.KEY_PATTERN.match("uploads/abc-123/job_1.csv") and not lf.KEY_PATTERN.match("uploads/../x/job.csv")
    print("PASS edge cases")


if __name__ == "__main__":
    test_edge_cases()
    run(SAMPLES / "sample_sales.csv")
    run(SAMPLES / "sample_sales.xlsx")
