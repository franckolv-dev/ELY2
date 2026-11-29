"""Configuration sans ouvrir le code : clé écrite dans .env, vérifiée, depuis la machine d'Ely seulement."""
from __future__ import annotations

from ely import config


def test_env_var_replaces_the_empty_line_and_keeps_the_rest(setup_env):
    setup_env.write_text("# Modèles\nANTHROPIC_API_KEY=\nELY_PORT=8000\n")
    config.set_env_var("ANTHROPIC_API_KEY", "sk-ant-1")
    assert setup_env.read_text() == "# Modèles\nANTHROPIC_API_KEY=sk-ant-1\nELY_PORT=8000\n"
    assert config.settings.anthropic_api_key == "sk-ant-1"


def test_env_var_keeps_comments_and_export(setup_env):
    setup_env.write_text("# ANTHROPIC_API_KEY=ancienne\nexport ANTHROPIC_API_KEY=a\n")
    config.set_env_var("ANTHROPIC_API_KEY", "b")
    assert setup_env.read_text() == "# ANTHROPIC_API_KEY=ancienne\nexport ANTHROPIC_API_KEY=b\n"


def test_env_var_appends_after_a_last_line_without_newline(setup_env):
    setup_env.write_text("ELY_PORT=8000")
    config.set_env_var("OPENAI_API_KEY", "k")
    assert setup_env.read_text() == "ELY_PORT=8000\nOPENAI_API_KEY=k\n"


def test_env_file_is_created_private(setup_env):
    config.set_env_var("OPENAI_API_KEY", "k")
    assert setup_env.read_text() == "OPENAI_API_KEY=k\n"
    assert setup_env.stat().st_mode & 0o777 == 0o600
