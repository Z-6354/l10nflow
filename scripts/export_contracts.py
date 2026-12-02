"""Generate offline API/config contracts from the implementation source of truth."""

import argparse
import json
from pathlib import Path

from l10n_platform.domain.config import CONFIG_TYPES, ConfigInput
from l10n_platform.domain.projects import OnboardInput, RepositoryInspection
from l10n_platform.domain.release import ChannelManifestEnvelope
from l10n_platform.main import create_app
from l10n_platform.settings import Settings

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    app = create_app(Settings(database_url="sqlite:///state/contract-generation.sqlite"))
    outputs = {ROOT / "openapi/admin-v1.json": app.openapi()}
    outputs[ROOT / "schemas/onboard.v1.json"] = OnboardInput.model_json_schema()
    outputs[ROOT / "schemas/repository-inspection.v1.json"] = (
        RepositoryInspection.model_json_schema()
    )
    outputs[ROOT / "schemas/channel-manifest.v1.json"] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://l10nflow.example.com/schemas/channel-manifest.v1.json",
        **ChannelManifestEnvelope.model_json_schema(),
    }
    config_schema = ConfigInput.model_json_schema()
    config_schema["$defs"] = config_schema.get("$defs", {}) | {
        model.__name__: model.model_json_schema() for model in CONFIG_TYPES.values()
    }
    config_schema["allOf"] = [
        {
            "if": {"properties": {"kind": {"const": kind}}},
            "then": {"properties": {"content": {"$ref": f"#/$defs/{model.__name__}"}}},
        }
        for kind, model in CONFIG_TYPES.items()
    ]
    # Nested models need to live at the root for local JSON Schema references.
    for model in CONFIG_TYPES.values():
        nested = model.model_json_schema().get("$defs", {})
        config_schema["$defs"].update(nested)
    outputs[ROOT / "schemas/config.v1.json"] = config_schema
    for kind, model in CONFIG_TYPES.items():
        outputs[ROOT / f"schemas/{kind}.v1.json"] = model.model_json_schema()
    for path, value in outputs.items():
        content = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
        if args.check:
            if not path.is_file() or path.read_text() != content:
                raise SystemExit(f"Contract drift: {path.relative_to(ROOT)}")
        else:
            path.write_text(content)
    app.state.engine.dispose()
    print(f"{'Checked' if args.check else 'Generated'} {len(outputs)} contracts")


if __name__ == "__main__":
    main()
