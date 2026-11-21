libvpn v{version}, built from {short_sha} on main.

Download the DMG for your Mac:
- libvpn-{version}-macos-arm64.dmg — Apple silicon
- libvpn-{version}-macos-x86_64.dmg — Intel

Open the DMG and drag libvpn.app to Applications. The app is not notarized, so before the first launch run:
sudo xattr -cr /Applications/libvpn.app

SHA256SUMS lists the checksums of all assets.
