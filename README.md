# Independent Magpie releases

This repository builds and publishes the `vg188/magpie` fork. The source
repository owns application code; this repository owns release workflows,
the update signing secret, build provenance and the `updates` branch.

Download the desktop or CLI build from this repository's Releases page.
The fork includes custom provider retry policies and tracks official
Magpie source updates without using the official update channel.

## Updates

The application reads `latest.json`, `stable.json`, `daily.json` and
`notes.json` from this repository's `updates` branch. Every installer hash
comes from `SHA256SUMS`, signed by this repository's independent Ed25519
key. The matching public key is compiled into the application; the
private key exists only as the `UPDATE_SIGNING_KEY` Actions secret here.
Build attestations name this repository's release workflow.

Only a complete verified release updates the branch. Publishing an older
version never replaces the newest update. Stable and Daily picks are
recomputed hourly from this fork's verified release history: Stable uses
the week's Monday cutoff minus three days, Daily the latest 20:00 UTC
cutoff. The first release bootstraps both channels; urgent releases can
advance them immediately.

## Release

Run the Release workflow with a full source commit SHA, a version such as
`0.1.5475-vg188.retry.2`, and `publish=true`. The source must belong to
`vg188/magpie`'s main branch before publication. The source repository's
Fork Release workflow dispatches this workflow after changes are pushed.

All compilation and tests run in GitHub Actions. Release assets include
builds made alongside verification; publication waits for every check and
every platform. The assets cover
both Windows architectures, native Linux and macOS architectures, seven
CLI targets, checksums, the signature and `BUILD-INFO.txt` (18 files).
macOS packages are ad-hoc signed and are not Apple notarized; Windows
executables have no Authenticode certificate. The updater still checks
the independent signature, file hashes and GitHub build provenance.

The first installation replaces a different installed official or fork
copy without comparing unrelated numeric version sequences. Existing
provider settings and install locations are retained. Subsequent updates
use this repository automatically.
