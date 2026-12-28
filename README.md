# AI Video

**Application** · Source under review

Assemble video from editing instructions and source media. Private handoff verification is unavailable in this edition.

[Current scope](docs/STATUS.md) · [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md)

## Try a small example

Start with [`examples/authoring/brand-cards/authoring.json`](examples/authoring/brand-cards/authoring.json).

Use a generated clip with known duration. Review the timeline and export to a new folder. The workbench and Python engine have separate dependencies. Clean temporary renders after checking the result.

## Scope and data

A Python wheel covers one component. Use synthetic media and keep previews on loopback. The supplied local server configuration can listen beyond this computer.

Use fictional inputs in a separate workspace. Keep credentials, personal data, exports and backups outside the checkout.

## Check the source

GitHub Actions checks documentation and automation policy, then runs the workbench type checks, tests and production build. These jobs use no private media and do not validate rendering or deployment.

Use Node 24.18 or a compatible later 24.x release and `pnpm@10.24.0`. See [package scripts](workbench/package.json) for the available checks. Start in a clean checkout at the repository root.

```sh
cd workbench
pnpm install --frozen-lockfile --ignore-scripts
pnpm run build
```

The workbench lives under `workbench/`. Local Make and Compose previews use loopback. Treat the uploads, projects and rendered media directories as private.

These checks cover selected components. See [validation boundaries](docs/STATUS.md) before using the results to assess a release.

## License

[MIT](LICENSE) applies to the original project material. Third-party components retain their own terms.
