#!/usr/bin/env bash
# Datapi end-to-end demo: dataset → schema → generated API → tests → docs → deploy bundle → SelfHeal.
# Runs entirely in a temp dir; nothing touches your working tree.
set -euo pipefail

DEMO_DIR="$(mktemp -d /tmp/datapi-demo.XXXXXX)"
trap 'echo "Demo artifacts in: ${DEMO_DIR}"' EXIT

DATAPI="${DATAPI:-datapi}"
PYTHON="${PYTHON:-python3}"

echo "== 1. Author a representative dataset"
cat > "${DEMO_DIR}/products.csv" <<'CSV'
id,sku,title,price,quantity,category,rating,created
1,SKU-00001,Workbench Pro,249.99,14,tools,4.8,2025-01-15
2,SKU-00002,Shelf Unit,89.50,37,home,4.2,2025-02-03
3,SKU-00003,Garden Kit,34.99,120,garden,4.6,2025-03-11
4,SKU-00004,Sensor Hub,129.00,8,tech,4.9,2025-01-28
5,SKU-00005,Tool Cart,199.99,22,tools,4.4,2025-02-19
CSV
echo "   → ${DEMO_DIR}/products.csv"

echo "== 2. Inspect — schema inference"
"${DATAPI}" inspect --data "${DEMO_DIR}/products.csv"

echo "== 3. Generate — secure API project (auth + durable sqlite)"
"${DATAPI}" generate --data "${DEMO_DIR}/products.csv" \
    --auth api-key --db sqlite --out "${DEMO_DIR}/products-api"

echo "== 4. Test — run the generated suite (functional + contract + hostile-input)"
cd "${DEMO_DIR}/products-api"
"${PYTHON}" -m venv .venv 2>/dev/null || true
# use an existing interpreter if venv creation was skipped/failed
PYBIN="${DEMO_DIR}/products-api/.venv/bin/python"; [ -x "${PYBIN}" ] || PYBIN="${PYTHON}"
"${PYBIN}" -m pip install -q -r requirements.txt pytest httpx 2>/dev/null || true
"${PYBIN}" -m pytest tests/ -q

echo "== 5. Docs — branded static reference emitted at:"
echo "   ${DEMO_DIR}/products-api/docs/api-reference.html"

echo "== 6. Deploy artifacts — Dockerfile + terraform/"
ls "${DEMO_DIR}/products-api/Dockerfile" "${DEMO_DIR}/products-api/terraform" 2>/dev/null || true

echo "== 7. SelfHeal — simulate upstream drift, get a gated report"
cat > "${DEMO_DIR}/products-v2.csv" <<'CSV'
id,sku,name,price,quantity,category,rating,created,supplier_id
1,SKU-00001,Workbench Pro,249.99,14,tools,4.8,2025-01-15,7
CSV
cd - >/dev/null
"${DATAPI}" heal --old "${DEMO_DIR}/products.csv" --new "${DEMO_DIR}/products-v2.csv" \
    --report "${DEMO_DIR}/drift.json" || echo "   exit=$? (2 = breaking drift detected, CI gate)"
cat "${DEMO_DIR}/drift.json"

echo ""
echo "Demo complete: dataset → API → tests → docs → deploy artifacts → drift gate."
