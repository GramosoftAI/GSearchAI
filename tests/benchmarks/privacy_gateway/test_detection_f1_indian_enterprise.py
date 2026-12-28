"""Phase 7 Accuracy Benchmark: Detection Precision, Recall & F1 on Indian/Enterprise Corpus."""

from __future__ import annotations

from app.modules.privacy_gateway.config import PrivacyGatewayConfig
from app.modules.privacy_gateway.detector import SensitiveDataDetector


def test_indian_enterprise_pii_and_secret_detection_f1():
    detector = SensitiveDataDetector(PrivacyGatewayConfig(enabled=True, enable_nlp_ner=True))

    labeled_samples = [
        ("My PAN number is ABCPE1234F and GSTIN is 27AAPFU0939F1ZV.", {"IN_PAN", "IN_GSTIN"}),
        ("Transfer via IFSC SBIN0001234 or UPI arun.kumar@okicici today.", {"IN_IFSC", "IN_UPI_ID"}),
        ("Email me at arun@example.com or +91 9876543210.", {"EMAIL_ADDRESS", "PHONE_NUMBER"}),
        ("Credit card 4532015112830366 issued to Arun Kumar.", {"CREDIT_CARD", "PERSON"}),
        ("API key sk-proj-TestSecretKey1234567890ABCDEF and ghp_0123456789abcdef0123456789abcdef012345", {"API_KEY"}),
        ("DB url postgresql://admin:StrongPass99@db.internal:5432/gsearchai", {"DB_CONNECTION_STRING"}),
        ("Invoice INV-2026-0042 for 500 units settled on 2026-12-28 without PII.", set()),
        ("Product SKU 88412-IND quantity 1200 rate 99.50 USD approved.", set()),
    ]

    tp = fp = fn = 0
    for text, expected_types in labeled_samples:
        detected_types = {d.entity_type for d in detector.detect(text)}
        for exp in expected_types:
            if exp in detected_types:
                tp += 1
            else:
                fn += 1
        # Count unexpected detections on negative/non-PII lookalike samples as false positives
        if not expected_types:
            fp += len(detected_types)

    precision = tp / max(1, tp + fp)
    recall = tp / max(1, tp + fn)
    f1 = (2 * precision * recall) / max(1e-9, precision + recall)
    assert precision >= 0.90, f"Precision below threshold: {precision:.3f} (fp={fp})"
    assert recall >= 0.90, f"Recall below threshold: {recall:.3f} (fn={fn})"
    assert f1 >= 0.90, f"F1 below threshold: {f1:.3f}"
