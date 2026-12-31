#!/usr/bin/env bash
# Smoke-test the health and bulk endpoints. Needs HTTPie (`http`).
# Usage: QFA_API_KEY=<key> ./scripts/test-api.sh [base_url]

set -euo pipefail

BASE_URL="${1:-${BASE_URL:-http://localhost:8000}}"

QFA_API_KEY="${QFA_API_KEY:-invalid-for-testing-12345}"

RECORDS='[
  {
    "id": "doc-001",
    "content": "The water distribution was well organized but we had to wait for three hours.",
    "metadata": {"created": "2024-06-01T12:00:00Z", "coding_level_1": "Water"}
  },
  {
    "id": "doc-002",
    "content": "Medical staff were very professional. Medicine supply was insufficient.",
    "metadata": {"created": "2024-06-02T09:30:00Z", "coding_level_1": "Health"}
  }
]'

echo "Testing against ${BASE_URL}"

echo "=== Health check ==="
http --check-status GET "${BASE_URL}/v1/health"

echo "=== Analyze bulk ==="
http --check-status POST "${BASE_URL}/v1/analyze-bulk" \
  "Authorization:Bearer ${QFA_API_KEY}" \
  feedback_records:="${RECORDS}" \
  prompt="Summarize the main themes and sentiment of the feedback."

echo "=== Summarize bulk ==="
http --check-status POST "${BASE_URL}/v1/summarize-bulk" \
  "Authorization:Bearer ${QFA_API_KEY}" \
  feedback_records:="${RECORDS}" \
  output_language="English"
