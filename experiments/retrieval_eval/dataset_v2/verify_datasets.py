import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "corpus_v2"
DOCS = CORPUS / "documents"
DATASETS = ROOT / "dataset_v2"

HOLDOUT_A = {
    "order_management_sop.md",
    "payment_processing_policy.md",
    "inventory_operations_sop.md",
    "account_operations_guide.md",
    "finance_credit_memo_policy.md",
}
HOLDOUT_B = {
    "support_queue_routing.md",
    "carrier_exception_playbook.md",
    "returns_warehouse_sop.md",
    "access_control_sop.md",
    "procurement_vendor_policy.md",
    "platform_uptime_sla.md",
}


def parse_registry():
    facts = {}
    text = (CORPUS / "FACT_REGISTRY.md").read_text()
    for line in text.splitlines():
        if not line.startswith("| F-"):
            continue
        cols = [col.strip() for col in line.strip().strip("|").split("|")]
        if len(cols) >= 8:
            testable = "Yes" if re.search(r"\|\s*Yes\s*\|", line) else "No"
            facts[cols[0]] = {
                "document": cols[1].strip("`"),
                "section": cols[2],
                "evidence": cols[3],
                "testable": testable,
            }
    return facts


def validate_dataset(filename, expected_dataset, holdout):
    items = json.loads((DATASETS / filename).read_text())
    assert len(items) >= 24, f"{filename}: only {len(items)} questions"
    ids = set()
    for item in items:
        assert item["dataset"] == expected_dataset
        assert item["id"] not in ids
        ids.add(item["id"])
        assert item["fact_ids"], f"{item['id']}: no fact IDs"
        assert item["source_documents"], f"{item['id']}: no source documents"
        assert item["sections"], f"{item['id']}: no sections"
        assert item["evidence_quotes"], f"{item['id']}: no evidence quotes"

        assert set(item["source_documents"]) <= holdout, f"{item['id']}: source outside holdout"
        for doc in item["source_documents"]:
            assert doc in holdout

        for fact_id in item["fact_ids"]:
            fact = facts.get(fact_id)
            assert fact, f"{item['id']}: unknown fact {fact_id}"
            assert fact["testable"] == "Yes", f"{item['id']}: fact {fact_id} not testable"
            assert fact["document"] in item["source_documents"], (
                f"{item['id']}: fact {fact_id} document mismatch"
            )

        for doc in item["source_documents"]:
            source = (DOCS / doc).read_text()
            matching_quotes = [
                quote for quote in item["evidence_quotes"]
                if quote in source
            ]
            for quote in item["evidence_quotes"]:
                assert quote in source, f"{item['id']}: missing verbatim quote in {doc}: {quote}"
            assert matching_quotes, f"{item['id']}: no evidence quote matched {doc}"

    return items


facts = parse_registry()
a = validate_dataset("dataset_a.json", "A", HOLDOUT_A)
b = validate_dataset("dataset_b.json", "B", HOLDOUT_B)

assert not (HOLDOUT_A & HOLDOUT_B), "Holdout document overlap"
assert len(a) >= 24 and len(b) >= 24

a_docs = {doc for item in a for doc in item["source_documents"]}
b_docs = {doc for item in b for doc in item["source_documents"]}
assert not (a_docs & b_docs), f"Dataset source-document overlap: {a_docs & b_docs}"

blocked = [
    "$150", "$9.99", "$1,000", "30 calendar days", "14 calendar days",
    "15%", "$2,500", "30 minutes", "7 calendar days", "10 units",
    "50 units", "70 lb", "12 months", "24 months", "ISO 9241",
    "privacy@novaforge.example", "security@novaforge.example",
    "10:00–16:00", "1 hour", "14 days", "7 years", "3 years",
]
for item in a + b:
    needle_text = " ".join([
        item["question"],
        item["ground_truth"],
        *item["evidence_quotes"],
    ]).lower()
    for needle in blocked:
        assert needle.lower() not in needle_text, (
            f"{item['id']}: blocked legacy needle {needle}"
        )

print(f"PASS: Dataset A={len(a)}, Dataset B={len(b)}")
print(f"PASS: Holdout A documents={sorted(HOLDOUT_A)}")
print(f"PASS: Holdout B documents={sorted(HOLDOUT_B)}")
print("PASS: Document holdouts disjoint")
print("PASS: 100% fact IDs exist and Testable=Yes")
print("PASS: 100% evidence quotes are verbatim in cited source files")
print("PASS: No blocked legacy Q1-Q47 canonical needles found")
