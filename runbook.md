# Creating a new version

- Publish the release's What's New announcement (`web/src/catalog/changelog.json`)
- Increment version in manifest.json
- Update docs as necessary
- Zip it, test it
- Commit, create GH tag
- Upload the new version
- Test the new version
- Update sentry with `sentry-release` command
