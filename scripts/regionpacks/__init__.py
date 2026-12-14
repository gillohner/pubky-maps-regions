"""The region pack pipeline of Pubky Maps: region list, cutting, manifest, release upload.

Everything here needs only Python's standard library. Signing and checking a signature
(sign_manifest.py, verify_manifest.py) also need the `cryptography` package.
"""

# Sent with every request the pipeline makes itself (Geofabrik, GitHub).
USER_AGENT = "pubky-maps-regions (+https://github.com/gillohner/pubky-maps-regions)"
