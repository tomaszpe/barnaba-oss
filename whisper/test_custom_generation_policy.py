"""The model loader uses built-in generation without looking up repository Python."""
from unittest.mock import patch

import pytest
from transformers import WhisperConfig, WhisperForConditionalGeneration
from transformers.generation import GenerationMixin

import whisper_service


@pytest.mark.parametrize("trust", [False, True])
def test_repository_generation_code_is_never_queried(trust):
    with patch("transformers.generation.utils.get_cached_module_file") as fetch:
        with pytest.raises(OSError, match="built-in"):
            GenerationMixin.load_custom_generate(None, "example/other-model", trust_remote_code=trust)
    fetch.assert_not_called()


def test_from_pretrained_keeps_builtin_whisper_generation(tmp_path):
    config = WhisperConfig(vocab_size=16, d_model=8, encoder_layers=1, decoder_layers=1,
                           encoder_attention_heads=1, decoder_attention_heads=1,
                           encoder_ffn_dim=16, decoder_ffn_dim=16, max_source_positions=8,
                           max_target_positions=8, pad_token_id=0, bos_token_id=1,
                           eos_token_id=2, decoder_start_token_id=1)
    WhisperForConditionalGeneration(config).save_pretrained(tmp_path)
    with patch("transformers.generation.utils.get_cached_module_file") as fetch:
        loaded = WhisperForConditionalGeneration.from_pretrained(tmp_path, local_files_only=True)
    fetch.assert_not_called()
    assert loaded.generate.__func__ is WhisperForConditionalGeneration.generate
