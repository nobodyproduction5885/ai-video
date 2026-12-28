# AI Video · Current scope

Assemble video from editing instructions and source media. Private handoff verification is unavailable in this edition.

A Python wheel covers one component. Use synthetic media and keep previews on loopback. The supplied local server configuration can listen beyond this computer.

## Validation boundaries

Start with the [source instructions](../README.md) and the [example or implementation](../examples/authoring/brand-cards/authoring.json). Compare the observed result with the expected behavior before relying on it.

The workbench lives under `workbench/`. Local Make and Compose previews use loopback. Treat the uploads, projects and rendered media directories as private.

Run `python scripts/check-public-source.py` with Python 3.10 or later for an offline link and inventory check. It does not install dependencies, start a service or validate application behavior.

## Roadmap and limits

The status labels below come from source or project notes. A TODO records an idea without a delivery date or commitment.

- **Disabled** · Private producer revision is unconfigured. [Source](../app/composition/packages.py)

## Test references

- [`tests/test_audio_timeline.py`](../tests/test_audio_timeline.py)
- [`tests/test_authoring_compiler.py`](../tests/test_authoring_compiler.py)
- [`tests/test_composition.py`](../tests/test_composition.py)

## Reporting results

Record the commit, operating system, tool versions, exact command and observed output. Distinguish source checks from interactive use, installation and release qualification. Mark checks that require unavailable inputs as unverified.
