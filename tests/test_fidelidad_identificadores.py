"""OCR sign marks from technical papers and damaged text."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fidelidad_capa as fc


def test_identifiers_are_absent_from_sign_counts_and_repeated_marks():
    text = ("reasoning_effort, (max_tokens) subject_model give_up adjust_context "
            "reset_context final_estimate NOT_INFLUENCED multi_part_name_v2.")
    measure = fc.medir_markdown(text)
    assert measure["marks"]["sign"] == 0
    assert measure["most_repeated_marks"] == []


def test_unexplained_underscores_and_broken_signs_still_count():
    for text in ("_", "le_~tra", "señ_al", "c|ue", "max_tokens~roto", "max_tokens_~roto"):
        assert fc.marcas_de_unidad(text)["sign"] == 1, text
