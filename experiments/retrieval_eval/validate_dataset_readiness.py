import json
import re
from collections import Counter
from pathlib import Path


ROOT = Path(__file__).resolve().parent
CORPUS = ROOT / "corpus_v2"
DOCS = CORPUS / "documents"
DATASET_DIR = ROOT / "dataset_v2"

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


def split_registry_row(line):
    return [value.strip() for value in re.split(r"(?<!\\)\|", line.strip().strip("|"))]


def parse_registry():
    facts = {}
    for line in (CORPUS / "FACT_REGISTRY.md").read_text().splitlines():
        if not line.startswith("| F-"):
            continue
        cols = split_registry_row(line)
        if len(cols) >= 8:
            facts[cols[0]] = {
                "document": cols[1].strip("`"),
                "section": cols[2],
                "testable": cols[6],
            }
    return facts


def compact(text):
    return re.sub(r"\s+", " ", text).lower()


facts = parse_registry()
datasets = {}
issues = []

for name, dataset, holdout in (
    ("A", "dataset_a.json", HOLDOUT_A),
    ("B", "dataset_b.json", HOLDOUT_B),
):
    items = json.loads((DATASET_DIR / dataset).read_text())
    datasets[name] = items
    if len(items) < 24:
        issues.append(f"Dataset {name}: fewer than 24 questions")

    for item in items:
        if item["dataset"] != name:
            issues.append(f"{item['id']}: dataset field mismatch")
        if set(item["source_documents"]) - holdout:
            issues.append(
                f"{item['id']}: source documents outside Holdout_{name}: "
                f"{sorted(set(item['source_documents']) - holdout)}"
            )

        for fact_id in item["fact_ids"]:
            fact = facts.get(fact_id)
            if fact is None:
                issues.append(f"{item['id']}: unknown fact ID {fact_id}")
                continue
            if fact["testable"] != "Yes":
                issues.append(f"{item['id']}: fact {fact_id} is not Testable=Yes")
            if fact["document"] not in item["source_documents"]:
                issues.append(
                    f"{item['id']}: fact {fact_id} cites {fact['document']} "
                    f"but source_documents is {item['source_documents']}"
                )
            if fact["section"] not in item["sections"]:
                issues.append(
                    f"{item['id']}: fact {fact_id} section {fact['section']} "
                    f"is not listed in sections"
                )

        for doc in item["source_documents"]:
            source_path = DOCS / doc
            if not source_path.exists():
                issues.append(f"{item['id']}: missing source document {doc}")
                continue
            source = source_path.read_text()
            for quote in item["evidence_quotes"]:
                if quote not in source:
                    issues.append(
                        f"{item['id']}: evidence quote not verbatim in {doc}: {quote}"
                    )
                    continue
                if len(quote.strip()) < 12:
                    issues.append(
                        f"{item['id']}: evidence quote may be too short/trivial: {quote}"
                    )
                if not re.search(r"[A-Za-z]", quote):
                    issues.append(
                        f"{item['id']}: evidence quote lacks textual context: {quote}"
                    )

        if not item["question"].strip().endswith("?"):
            issues.append(f"{item['id']}: question is not phrased as a question")
        if not item["ground_truth"].strip():
            issues.append(f"{item['id']}: ground_truth is empty")

holdout_overlap = HOLDOUT_A & HOLDOUT_B
if holdout_overlap:
    issues.append(f"Holdout overlap: {sorted(holdout_overlap)}")

dataset_overlap = {
    doc
    for item in datasets["A"] + datasets["B"]
    for doc in item["source_documents"]
} if False else set()

a_docs = {doc for item in datasets["A"] for doc in item["source_documents"]}
b_docs = {doc for item in datasets["B"] for doc in item["source_documents"]}
if a_docs & b_docs:
    issues.append(f"Dataset source overlap: {sorted(a_docs & b_docs)}")

blocked_literals = [
    "$150", "$9.99", "$1,000", "$2,500", "30 calendar days",
    "14 calendar days", "15%", "30 minutes", "7 calendar days",
    "10 units", "50 units", "70 lb", "12 months", "24 months",
    "ISO 9241", "privacy@novaforge.example", "security@novaforge.example",
    "10:00–16:00", "within 1 hour", "14 days", "7 years", "3 years",
    "open ticket `refund_request`",
]
blocked_semantic_phrases = [
    ("delivery transit times by shipping method", "delivery methods"),
    ("lost package replace refund", "lost package"),
    ("late delivery refund eligibility", "late delivery"),
    ("pto notice", "paid time off"),
    ("ticket priority first response", "priority first response"),
    ("open to closed without resolution", "resolution note"),
    ("card refund 3 to 5 business days", "card refund"),
    ("bank transfer refund 5 to 10 business days", "bank refund"),
    ("does not store full payment card numbers", "payment card number"),
    ("backorders above 50 units", "backorder"),
    ("hardware replacement collection", "replacement collection"),
]

all_items = datasets["A"] + datasets["B"]
for item in all_items:
    audit_text = compact(" ".join([
        item["question"],
        item["ground_truth"],
        *item["evidence_quotes"],
    ]))
    for needle in blocked_literals:
        if compact(needle) in audit_text:
            issues.append(f"{item['id']}: literal legacy exclusion match: {needle}")
    for blocked_theme, context_hint in blocked_semantic_phrases:
        if blocked_theme in audit_text:
            issues.append(
                f"{item['id']}: semantic legacy exclusion match: {blocked_theme}"
            )

for name in ("A", "B"):
    items = datasets[name]
    if len(items) != len({item["id"] for item in items}):
        issues.append(f"Dataset {name}: duplicate question IDs")

print("DATASET_COUNTS")
for name in ("A", "B"):
    print(name, len(datasets[name]))

print("DOCUMENT_COUNTS")
for name in ("A", "B"):
    counts = Counter()
    for item in datasets[name]:
        for doc in item["source_documents"]:
            counts[doc] += 1
    for doc, count in sorted(counts.items()):
        print(name, doc, count)

print("TOPIC_COUNTS")
for name in ("A", "B"):
    for topic, count in sorted(Counter(item["topic"] for item in datasets[name]).items()):
        print(name, topic, count)

print("TYPE_COUNTS")
for name in ("A", "B"):
    for type_name, count in sorted(Counter(item["difficulty_or_type"] for item in datasets[name]).items()):
        print(name, type_name, count)

print("ISSUES")
if issues:
    for issue in issues:
        print(issue)
else:
    print("NONE")
