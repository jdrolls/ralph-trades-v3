#!/usr/bin/env bash
#
# bump-version.sh - Update version across Ralph Trades V3
#
# Usage:
#   ./scripts/bump-version.sh 3.11.0 "Feature Name"
#   ./scripts/bump-version.sh 3.10.2              # No codename
#
# This script updates:
#   1. VERSION file (single source of truth)
#   2. AGENTS.md header (AI agent entry point)
#   3. CHANGELOG.md (adds placeholder entry)
#
# All other docs have version headers REMOVED to avoid duplication.
#

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(dirname "$SCRIPT_DIR")"

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

usage() {
    echo "Usage: $0 <version> [codename]"
    echo ""
    echo "Examples:"
    echo "  $0 3.11.0 'Multi-Contract Support'"
    echo "  $0 3.10.2"
    echo ""
    echo "This updates VERSION, AGENTS.md, and adds a CHANGELOG.md entry."
    exit 1
}

if [[ $# -lt 1 ]]; then
    usage
fi

NEW_VERSION="$1"
CODENAME="${2:-}"
TODAY=$(date +%Y-%m-%d)

# Validate version format (semver-ish)
if ! [[ "$NEW_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo -e "${RED}Error: Version must be in format X.Y.Z (e.g., 3.11.0)${NC}"
    exit 1
fi

echo -e "${GREEN}Bumping version to ${NEW_VERSION}${NC}"
[[ -n "$CODENAME" ]] && echo -e "${GREEN}Codename: ${CODENAME}${NC}"

# 1. Update VERSION file
echo "$NEW_VERSION" > "$ROOT_DIR/VERSION"
echo -e "  ${GREEN}✓${NC} VERSION"

# 2. Update AGENTS.md header
VERSION_LINE="> **Version:** ${NEW_VERSION}"
[[ -n "$CODENAME" ]] && VERSION_LINE="$VERSION_LINE ($CODENAME)"
VERSION_LINE="$VERSION_LINE  "

# Update the version line in AGENTS.md (line starts with "> **Version:**")
sed -i.bak "s|^> \*\*Version:\*\*.*|${VERSION_LINE}|" "$ROOT_DIR/AGENTS.md"
rm -f "$ROOT_DIR/AGENTS.md.bak"

# Update the date line
sed -i.bak "s|^> \*\*Updated:\*\*.*|> **Updated:** ${TODAY}  |" "$ROOT_DIR/AGENTS.md"
rm -f "$ROOT_DIR/AGENTS.md.bak"

echo -e "  ${GREEN}✓${NC} AGENTS.md"

# 3. Add CHANGELOG.md entry (at top, after header)
CHANGELOG_ENTRY="## [${NEW_VERSION}] - ${TODAY}"
[[ -n "$CODENAME" ]] && CHANGELOG_ENTRY="$CHANGELOG_ENTRY - ${CODENAME}"

# Check if this version already exists in CHANGELOG
if grep -q "^\## \[${NEW_VERSION}\]" "$ROOT_DIR/CHANGELOG.md"; then
    echo -e "  ${YELLOW}⚠${NC} CHANGELOG.md already has ${NEW_VERSION} entry"
else
    # Insert after the first line (# Ralph Trades V3 - Changelog)
    sed -i.bak "2i\\
\\
${CHANGELOG_ENTRY}\\
\\
### Changed\\
- TODO: Document changes\\
\\
---\\
" "$ROOT_DIR/CHANGELOG.md"
    rm -f "$ROOT_DIR/CHANGELOG.md.bak"
    echo -e "  ${GREEN}✓${NC} CHANGELOG.md (added placeholder entry)"
fi

# Summary
echo ""
echo -e "${GREEN}Version bumped to ${NEW_VERSION}${NC}"
echo ""
echo "Files updated:"
echo "  - VERSION"
echo "  - AGENTS.md"
echo "  - CHANGELOG.md"
echo ""
echo -e "${YELLOW}Next steps:${NC}"
echo "  1. Edit CHANGELOG.md to document actual changes"
echo "  2. git add -A && git commit -m 'Bump version to ${NEW_VERSION}'"
echo "  3. rsync to VPS and restart engine"
