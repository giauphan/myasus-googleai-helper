#!/bin/sh
# Blocks committing or pushing real domains, private endpoints, or secrets to GitHub.
set -eu

MODE="${1:-repo}"
REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
cd "$REPO_ROOT"

fail=0

is_placeholder() {
    val="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
    case "$val" in
        ""|*"domain.example"*|*"example.com"*|*"example.org"*|*"your-"*|*"your_"*|*"changeme"*|*"placeholder"*|*"localhost"*|*"127.0.0.1"*|*"gmail.com"*)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

# 1. Block tracked/staged runtime secret/config files
BANNED_FILES_RE='(^|/)(\.env|config/\.env|accounts_config\.json|config/accounts_config\.json|accounts_config.*copy.*\.json|accounts\.json|config/accounts\.json|session_cache\.json|config/session_cache\.json|kv_extract\.json|config/kv_extract\.json|device_state\.json|devices\.txt)$'

if [ "$MODE" = "staged" ]; then
    FILES_LIST="$(git diff --cached --name-only --diff-filter=ACMR)"
else
    FILES_LIST="$(git ls-tree -r --name-only HEAD)"
fi

if [ -n "$FILES_LIST" ]; then
    bad_files="$(printf '%s\n' "$FILES_LIST" | grep -E "$BANNED_FILES_RE" || true)"
    if [ -n "$bad_files" ]; then
        echo "[HOOK BLOCKED] Refusing to $MODE gitignored runtime/secret file(s):" >&2
        printf '  %s\n' "$bad_files" >&2
        fail=1
    fi
fi

# 2. Collect real domains/hosts/secrets dynamically from local gitignored config files (without storing them in git)
LOCAL_TERMS=""
add_term() {
    t="$(printf '%s' "${1:-}" | tr -d '\r\n' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
    [ "${#t}" -lt 6 ] && return 0
    if is_placeholder "$t"; then
        return 0
    fi
    LOCAL_TERMS="${LOCAL_TERMS}
${t}"
}

extract_host() {
    printf '%s' "$1" | sed -E 's#^[a-zA-Z0-9+.-]+://([^/@]+@)?([^/:?#]+).*#\2#'
}

for envf in ".env" "config/.env"; do
    [ -f "$envf" ] || continue
    while IFS= read -r line || [ -n "$line" ]; do
        line="$(printf '%s' "$line" | tr -d '\r')"
        case "$line" in
            \#*|"") continue ;;
        esac
        key="${line%%=*}"
        val="${line#*=}"
        val="$(printf '%s' "$val" | sed 's/^["'\'']//;s/["'\'']$//')"
        case "$key" in
            PROXY_GUARD_URL)
                h="$(extract_host "$val")"
                add_term "$h"
                base="$(printf '%s' "$h" | sed -E 's#^[^.]+\.([^.]+\.[^.]+)$#\1#')"
                add_term "$base"
                ;;
            MYASUS_REDIS_URL|REDIS_URL)
                h="$(extract_host "$val")"
                add_term "$h"
                pass="$(printf '%s' "$val" | sed -nE 's#^rediss?://[^:]+:([^@]+)@.*#\1#p')"
                add_term "$pass"
                ;;
        esac
    done < "$envf"
done

for cfgf in "accounts_config.json" "config/accounts_config.json"; do
    [ -f "$cfgf" ] || continue
    for dom in $(sed -nE 's/.*"email_domain"[[:space:]]*:[[:space:]]*"([^"]+)".*/\1/p' "$cfgf"); do
        add_term "$dom"
    done
    for u in $(sed -nE 's/.*"proxy_guard_url"[[:space:]]*:[[:space:]]*"([^"]+)".*/\1/p' "$cfgf"); do
        h="$(extract_host "$u")"
        add_term "$h"
        base="$(printf '%s' "$h" | sed -E 's#^[^.]+\.([^.]+\.[^.]+)$#\1#')"
        add_term "$base"
    done
    for u in $(sed -nE 's/.*"url"[[:space:]]*:[[:space:]]*"(rediss?:[^"]+)".*/\1/p' "$cfgf"); do
        h="$(extract_host "$u")"
        add_term "$h"
        pass="$(printf '%s' "$u" | sed -nE 's#^rediss?://[^:]+:([^@]+)@.*#\1#p')"
        add_term "$pass"
    done
    for gm in $(sed -nE 's/.*"gmail_user"[[:space:]]*:[[:space:]]*"([^"]+)".*/\1/p' "$cfgf"); do
        add_term "$gm"
    done
    for apw in $(sed -nE 's/.*"gmail_app_password"[[:space:]]*:[[:space:]]*"([^"]+)".*/\1/p' "$cfgf"); do
        [ "$(printf '%s' "$apw" | tr -d 'xX ')" != "" ] && add_term "$apw"
    done
done

UNIQUE_TERMS="$(printf '%s\n' "$LOCAL_TERMS" | sed '/^$/d' | sort -u)"

scan_content_match() {
    label="$1"
    pattern="$2"
    if [ "$MODE" = "staged" ]; then
        matches=""
        while IFS= read -r f; do
            [ -n "$f" ] || continue
            case "$f" in
                *.exe|*.png|*.jpg|*.jpeg|*.ico|*.zip|*.bin|*.dll) continue ;;
            esac
            hit="$(git show ":$f" 2>/dev/null | grep -nFi "$pattern" || true)"
            if [ -n "$hit" ]; then
                matches="${matches}${f}: ${hit}
"
            fi
        done <<EOF
$FILES_LIST
EOF
    else
        matches="$(git grep -nFi -- "$pattern" HEAD -- ':(exclude)*.exe' ':(exclude)*.png' ':(exclude)*.jpg' ':(exclude)*.zip' || true)"
    fi

    if [ -n "$matches" ]; then
        echo "[HOOK BLOCKED] $label detected in $MODE files:" >&2
        printf '%s\n' "$matches" | head -n 10 >&2
        fail=1
    fi
}

# 3. Check dynamically extracted local real domains/secrets
if [ -n "$UNIQUE_TERMS" ]; then
    while IFS= read -r term; do
        [ -n "$term" ] || continue
        scan_content_match "Real private domain/secret" "$term"
    done <<EOF
$UNIQUE_TERMS
EOF
fi

# 4. Structural static checks (works even on clean clones without local config/.env)
dump_relevant_lines() {
    if [ "$MODE" = "staged" ]; then
        while IFS= read -r f; do
            [ -n "$f" ] || continue
            case "$f" in
                *.exe|*.png|*.jpg|*.jpeg|*.ico|*.zip|*.bin|*.dll|.githooks/*) continue ;;
            esac
            git show ":$f" 2>/dev/null | awk -v fname="$f" '{print fname ":" NR ":" $0}'
        done <<EOF
$FILES_LIST
EOF
    else
        git grep -n -E 'PROXY_GUARD_URL=|proxy_guard_url|email_domain|rediss?://|gmail_app_password' HEAD -- ':(exclude).githooks/*' ':(exclude)*.exe' ':(exclude)*.png' ':(exclude)*.jpg' || true
    fi
}

RELEVANT_LINES="$(dump_relevant_lines)"

SUSPECT_PROXY="$(printf '%s\n' "$RELEVANT_LINES" | {
    grep -E '(PROXY_GUARD_URL=|\"proxy_guard_url\"[[:space:]]*:[[:space:]]*|proxy_guard_url:[[:space:]]*str[[:space:]]*=[[:space:]]*).*https?://' || true
} | {
    grep -viE 'domain\.example|example\.com|example\.org|your-domain|your-gateway|localhost|127\.0\.0\.1' || true
})"

SUSPECT_EMAIL_DOM="$(printf '%s\n' "$RELEVANT_LINES" | {
    grep -E '\"email_domain\"[[:space:]]*:[[:space:]]*\"[^\" ]' || true
} | {
    grep -viE 'domain\.example|example\.com|example\.org|your-domain' || true
})"

SUSPECT_REDIS="$(printf '%s\n' "$RELEVANT_LINES" | {
    grep -E 'rediss?://[^[:space:]@]+@[^[:space:]:/"]+' || true
} | {
    grep -viE 'YOUR_UPSTASH_PASSWORD@(your-redis-host\.upstash\.io|domain\.example|example\.com|localhost|127\.0\.0\.1)' || true
})"

for blk in "$SUSPECT_PROXY" "$SUSPECT_EMAIL_DOM" "$SUSPECT_REDIS"; do
    if [ -n "$blk" ]; then
        echo "[HOOK BLOCKED] Non-placeholder domain or credential in $MODE files:" >&2
        printf '%s\n' "$blk" | head -n 10 >&2
        fail=1
    fi
done

if [ "$fail" -ne 0 ]; then
    echo "[HOOK] Commit/Push aborted to protect real domains & credentials (see AGENTS.md)." >&2
    exit 1
fi

exit 0
