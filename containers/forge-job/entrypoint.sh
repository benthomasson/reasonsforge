#!/bin/bash

# Forge job container — runs document forge, derive-review-repair,
# or story generation tasks.
#
# TASK_TYPE determines what runs:
#   document-forge         — full pipeline: summarize → extract → derive → review → repair
#   derive-review-repair   — convergence loop on existing belief network
#   generate-stories       — generate Feed stories from beliefs
#   code-review            — multi-model code review with observation tools
#   cluster-derive         — discover clusters and run batch derive-review-repair
#   pr-review              — end-to-end PR review: clone, CI status, beliefs, review, comment
#   triage-issue           — agentic issue triage: belief check, actionability, verdict
#   fix-issue              — clone repo, run worker-bee on issue, push fix branch, open PR
#
# Mode 1: Edge API (set EDGE_BASE_URL + EDGE_TOKEN + TASK_ID)
#   Downloads DB/sources from the edge API, reports progress,
#   and uploads results via the API.
#
# Mode 2: Presigned URLs (set SOURCE_URL + RESULT_URL)
#   Downloads a tar.gz of sources and uploads results to presigned URLs.
#
# Required:
#   OPENAI_API_KEY   — LLM API key
#
# Optional:
#   TASK_TYPE        — task type (default: document-forge)
#   MODEL            — LLM model (default: openai:gpt-5.6-luna)
#   FORGE_MODE       — extraction mode (default: general)
#   MAX_ROUNDS       — max convergence rounds (default: 3)
#   DOMAIN_DESC      — domain description for derive context
#   TASK_CONFIG      — JSON task config (source_slugs, domain name, etc.)
#   GITHUB_TOKEN     — GitHub token for pr-review (clone, CI status, comment)

export PATH="/home/forge/.local/bin:$HOME/.local/bin:$PATH"

TASK_TYPE="${TASK_TYPE:-document-forge}"
MODEL="${MODEL:-openai:gpt-5.6-luna}"
FORGE_MODE="${FORGE_MODE:-general}"
MAX_ROUNDS="${MAX_ROUNDS:-3}"
PARALLEL="${PARALLEL:-1}"

WORK_DIR="/home/forge/workspace"
SOURCES_DIR="$WORK_DIR/sources"
DB_PATH="$WORK_DIR/reasons.db"

# ─── Helpers ───

post_status() {
    local status="$1"
    local stage="$2"
    local message="$3"
    echo "[$(date +%H:%M:%S)] [$status] $stage: $message"

    if [ -n "$EDGE_BASE_URL" ] && [ -n "$EDGE_TOKEN" ] && [ -n "$TASK_ID" ]; then
        curl -sf -X POST \
            "$EDGE_BASE_URL/tenants/$TENANT_ID/tasks/$TASK_ID/progress" \
            -H "Authorization: Bearer $EDGE_TOKEN" \
            -H "Content-Type: application/json" \
            -d "{\"stage\":\"$stage\",\"percent\":0}" \
            2>/dev/null || true
    elif [ -n "$CALLBACK_URL" ]; then
        curl -sf -X POST "$CALLBACK_URL" \
            -H "Content-Type: application/json" \
            -d "{\"status\":\"$status\",\"stage\":\"$stage\",\"message\":\"$message\"}" \
            2>/dev/null || true
    fi
}

report_complete() {
    local result_json="$1"
    if [ -n "$EDGE_BASE_URL" ] && [ -n "$EDGE_TOKEN" ] && [ -n "$TASK_ID" ]; then
        curl -sf -X POST \
            "$EDGE_BASE_URL/tenants/$TENANT_ID/tasks/$TASK_ID/result" \
            -H "Authorization: Bearer $EDGE_TOKEN" \
            -H "Content-Type: application/json" \
            -d "$result_json" \
            2>/dev/null || true
    fi
}

report_failure() {
    local error="$1"
    error=$(echo "$error" | tr '\n' ' ' | sed 's/"/\\"/g' | head -c 500)
    if [ -n "$EDGE_BASE_URL" ] && [ -n "$EDGE_TOKEN" ] && [ -n "$TASK_ID" ]; then
        curl -sf -X POST \
            "$EDGE_BASE_URL/tenants/$TENANT_ID/tasks/$TASK_ID/fail" \
            -H "Authorization: Bearer $EDGE_TOKEN" \
            -H "Content-Type: application/json" \
            -d "{\"error\":\"$error\"}" \
            2>/dev/null || true
    fi
}

FAILURE_REPORTED=0

on_error() {
    local exit_code=$?
    local line_no=$1
    echo "[$(date +%H:%M:%S)] [FATAL] Script failed at line $line_no with exit code $exit_code"
    if [ "$FAILURE_REPORTED" -eq 0 ]; then
        FAILURE_REPORTED=1
        report_failure "Container failed at line $line_no (exit $exit_code)"
    fi
    exit $exit_code
}

fail() {
    echo "[$(date +%H:%M:%S)] [FATAL] $1"
    FAILURE_REPORTED=1
    report_failure "$1"
    exit 1
}

trap 'on_error $LINENO' ERR
set -eE

# ─── Quick tasks that skip all setup ───

if [ "$TASK_TYPE" = "version" ]; then
    reasonsforge --version
    uv python list --only-installed 2>/dev/null || python3 --version
    exit 0
fi

# ─── Common: claim task ───

if [ -n "$EDGE_BASE_URL" ] && [ -n "$EDGE_TOKEN" ] && [ -n "$TASK_ID" ]; then
    echo "[$(date +%H:%M:%S)] Claiming task $TASK_ID (type=$TASK_TYPE)"
    curl -sf -X POST \
        "$EDGE_BASE_URL/tenants/$TENANT_ID/tasks/$TASK_ID/claim" \
        -H "Authorization: Bearer $EDGE_TOKEN" \
        -H "Content-Type: application/json" \
        -d '{}' \
        2>/dev/null || echo "[warn] Could not claim task (may already be claimed)"
fi

# ─── Common: download existing DB ───

download_db() {
    if [ -n "$EDGE_BASE_URL" ] && [ -n "$EDGE_TOKEN" ] && [ -n "$DOMAIN_ID" ]; then
        curl -sf \
            "$EDGE_BASE_URL/tenants/$TENANT_ID/domains/$DOMAIN_ID/download-db" \
            -H "Authorization: Bearer $EDGE_TOKEN" \
            -o "$DB_PATH" 2>/dev/null || true
        if [ -f "$DB_PATH" ] && [ -s "$DB_PATH" ]; then
            echo "[$(date +%H:%M:%S)] Downloaded existing DB ($(stat -c%s "$DB_PATH" 2>/dev/null || stat -f%z "$DB_PATH") bytes)"
        else
            rm -f "$DB_PATH"
        fi
    fi
}

# ─── Common: upload DB ───

upload_db() {
    if [ -n "$EDGE_BASE_URL" ] && [ -n "$EDGE_TOKEN" ] && [ -n "$DOMAIN_ID" ]; then
        post_status "running" "upload" "Uploading reasons.db to edge service"
        curl -sf -X POST \
            "$EDGE_BASE_URL/tenants/$TENANT_ID/domains/$DOMAIN_ID/import-reasons" \
            -H "Authorization: Bearer $EDGE_TOKEN" \
            -F "file=@$DB_PATH;type=application/octet-stream"
    elif [ -n "$RESULT_URL" ]; then
        post_status "running" "upload" "Uploading reasons.db"
        curl -sfL -X PUT "$RESULT_URL" \
            -H "Content-Type: application/octet-stream" \
            --data-binary @"$DB_PATH"
    fi
}

# ─── Common: extract domain desc from config ───

extract_domain_desc() {
    if [ -z "$DOMAIN_DESC" ] && [ -n "$TASK_CONFIG" ]; then
        DOMAIN_DESC=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('domain', ''))
" 2>/dev/null || true)
    fi
}

# ═══════════════════════════════════════════
# Task: document-forge
# ═══════════════════════════════════════════

run_document_forge() {
    post_status "running" "init" "Starting forge pipeline"

    mkdir -p "$SOURCES_DIR"

    if [ -n "$EDGE_BASE_URL" ] && [ -n "$EDGE_TOKEN" ] && [ -n "$TASK_CONFIG" ]; then
        post_status "running" "download" "Downloading source documents from edge API"
        SLUGS=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
for s in cfg.get('source_slugs', []):
    print(s)
" 2>/dev/null)

        if [ -n "$SLUGS" ]; then
            while IFS= read -r slug; do
                echo "  Downloading: $slug"
                CONTENT=$(curl -sf \
                    "$EDGE_BASE_URL/tenants/$TENANT_ID/domains/$DOMAIN_ID/sources/$slug" \
                    -H "Authorization: Bearer $EDGE_TOKEN" \
                    2>/dev/null)
                if [ -n "$CONTENT" ]; then
                    echo "$CONTENT" | python3 -c "
import sys, json
data = json.load(sys.stdin)
print(data.get('content', ''))
" > "$SOURCES_DIR/${slug}.md" 2>/dev/null
                fi
            done <<< "$SLUGS"
        fi
    elif [ -n "$SOURCE_URL" ]; then
        post_status "running" "download" "Downloading source documents"
        curl -sfL "$SOURCE_URL" -o /tmp/sources.tar.gz
        tar xzf /tmp/sources.tar.gz -C "$SOURCES_DIR"
        rm /tmp/sources.tar.gz
    elif [ -d "$SOURCES_DIR" ] && [ "$(ls -A "$SOURCES_DIR" 2>/dev/null)" ]; then
        : # sources already mounted
    else
        fail "No source documents: set EDGE_BASE_URL+TASK_CONFIG or SOURCE_URL"
    fi

    DOC_COUNT=$(find "$SOURCES_DIR" -type f | wc -l | tr -d ' ')
    if [ "$DOC_COUNT" -eq 0 ]; then
        fail "No documents were downloaded"
    fi
    post_status "running" "download" "Ready: $DOC_COUNT source documents"

    extract_domain_desc
    download_db

    cd "$WORK_DIR"
    reasonsforge forge init 2>/dev/null || true

    post_status "running" "pipeline" "Running forge pipeline (model=$MODEL, mode=$FORGE_MODE)"

    reasonsforge forge pipeline \
        --sources-dir "$SOURCES_DIR" \
        --recursive \
        --model "$MODEL" \
        --mode "$FORGE_MODE" \
        --rounds "$MAX_ROUNDS" \
        --parallel "$PARALLEL" \
        ${DOMAIN_DESC:+--domain "$DOMAIN_DESC"} \
        2>&1 | while IFS= read -r line; do
        echo "$line"
        case "$line" in
            *"Summarizing"*)  post_status "running" "summarize" "$line" ;;
            *"Extracting"*)   post_status "running" "extract" "$line" ;;
            *"Deriving"*)     post_status "running" "derive" "$line" ;;
            *"Reviewing"*)    post_status "running" "review" "$line" ;;
            *"Repairing"*)    post_status "running" "repair" "$line" ;;
            *"Deduplicat"*)   post_status "running" "deduplicate" "$line" ;;
            *"Indexing"*)     post_status "running" "index" "$line" ;;
        esac
    done

    if [ ! -f "$DB_PATH" ]; then
        fail "Pipeline completed but no reasons.db produced"
    fi

    BELIEF_COUNT=$(reasons --db "$DB_PATH" list 2>/dev/null | wc -l | tr -d ' ' || echo "0")
    post_status "running" "upload" "Pipeline complete: $BELIEF_COUNT beliefs"

    upload_db
    report_complete "{\"belief_count\":$BELIEF_COUNT}"
    post_status "completed" "done" "Domain ready: $BELIEF_COUNT beliefs"
}

# ═══════════════════════════════════════════
# Task: derive-review-repair
# ═══════════════════════════════════════════

run_derive_review_repair() {
    post_status "running" "init" "Starting derive-review-repair"

    extract_domain_desc
    download_db

    if [ ! -f "$DB_PATH" ]; then
        fail "No reasons.db available for derive-review-repair"
    fi

    BEFORE_COUNT=$(reasons --db "$DB_PATH" list 2>/dev/null | wc -l | tr -d ' ' || echo "0")

    cd "$WORK_DIR"
    reasonsforge forge init 2>/dev/null || true

    ROUNDS=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('rounds', 3))
" 2>/dev/null || echo "3")

    MAX_DERIVE=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('max_derive_rounds', 10))
" 2>/dev/null || echo "10")

    MIN_DEPTH=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('min_depth', 0))
" 2>/dev/null || echo "0")

    post_status "running" "derive" "Running derive-review-repair (model=$MODEL, rounds=$ROUNDS, min-depth=$MIN_DEPTH)"

    reasonsforge forge derive-review-repair \
        --model "$MODEL" \
        --rounds "$ROUNDS" \
        --max-derive-rounds "$MAX_DERIVE" \
        --min-depth "$MIN_DEPTH" \
        ${DOMAIN_DESC:+--domain "$DOMAIN_DESC"} \
        2>&1 | while IFS= read -r line; do
        echo "$line"
        case "$line" in
            *"Derive round"*) post_status "running" "derive" "$line" ;;
            *"Review"*)       post_status "running" "review" "$line" ;;
            *"Repair"*)       post_status "running" "repair" "$line" ;;
            *"Deduplicat"*)   post_status "running" "deduplicate" "$line" ;;
        esac
    done

    AFTER_COUNT=$(reasons --db "$DB_PATH" list 2>/dev/null | wc -l | tr -d ' ' || echo "0")
    post_status "running" "upload" "Derive complete: $BEFORE_COUNT → $AFTER_COUNT beliefs"

    upload_db
    report_complete "{\"before_count\":$BEFORE_COUNT,\"after_count\":$AFTER_COUNT}"
    post_status "completed" "done" "Derive complete: $BEFORE_COUNT → $AFTER_COUNT beliefs"
}

# ═══════════════════════════════════════════
# Task: generate-stories
# ═══════════════════════════════════════════

run_generate_stories() {
    post_status "running" "init" "Starting story generation"

    download_db

    if [ ! -f "$DB_PATH" ]; then
        fail "No reasons.db available for story generation"
    fi

    extract_domain_desc

    MAX_STORIES=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('max_stories', 8))
" 2>/dev/null || echo "8")

    ALGORITHMS=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(','.join(cfg.get('algorithms', ['insight', 'gated', 'recent', 'lesson'])))
" 2>/dev/null || echo "insight,gated,recent,lesson")

    post_status "running" "generating" "Generating stories (model=$MODEL, max=$MAX_STORIES)"

    python3 -I /home/forge/generate_stories.py \
        --db "$DB_PATH" \
        --model "$MODEL" \
        --domain "${DOMAIN_DESC:-}" \
        --domain-id "$DOMAIN_ID" \
        --tenant-id "$TENANT_ID" \
        --max-stories "$MAX_STORIES" \
        --algorithms "$ALGORITHMS" \
        --edge-url "$EDGE_BASE_URL" \
        --edge-token "$EDGE_TOKEN" \
        --task-id "$TASK_ID" \
        2>&1 | while IFS= read -r line; do
        echo "$line"
        case "$line" in
            *"generating"*) post_status "running" "generating" "$line" ;;
            *"created"*)    post_status "running" "generating" "$line" ;;
        esac
    done

    post_status "completed" "done" "Story generation complete"
}

# ═══════════════════════════════════════════
# Task: walk-commits
# ═══════════════════════════════════════════

run_walk_commits() {
    post_status "running" "init" "Starting walk-commits"

    REPO_DIR="/home/forge/repo"
    SINCE="${SINCE:-}"
    SINCE_COMMIT="${SINCE_COMMIT:-}"

    if [ ! -d "$REPO_DIR/.git" ]; then
        fail "No repo mounted at $REPO_DIR"
    fi

    download_db

    cd "$WORK_DIR"
    reasonsforge forge init 2>/dev/null || true

    BEFORE_COUNT=$(reasonsforge --db "$DB_PATH" list 2>/dev/null | wc -l | tr -d ' ' || echo "0")

    post_status "running" "walk" "Walking commits (model=$MODEL)"

    WALK_ARGS="--repo $REPO_DIR --model $MODEL --parallel $PARALLEL"
    if [ -n "$SINCE" ]; then
        WALK_ARGS="$WALK_ARGS --since $SINCE"
    elif [ -n "$SINCE_COMMIT" ]; then
        WALK_ARGS="$WALK_ARGS --since-commit $SINCE_COMMIT"
    else
        WALK_ARGS="$WALK_ARGS --since-last"
    fi

    reasonsforge code walk-commits $WALK_ARGS 2>&1 | while IFS= read -r line; do
        echo "$line"
        case "$line" in
            *"commit"*) post_status "running" "walk" "$line" ;;
            *"explor"*) post_status "running" "explore" "$line" ;;
        esac
    done

    post_status "running" "propose" "Proposing beliefs from entries"
    reasonsforge code propose-beliefs --model "$MODEL" 2>&1

    post_status "running" "accept" "Accepting proposals"
    reasonsforge code accept-beliefs 2>&1 || true

    post_status "running" "derive" "Deriving reasoning chains"
    reasonsforge code derive --model "$MODEL" 2>&1

    AFTER_COUNT=$(reasonsforge --db "$DB_PATH" list 2>/dev/null | wc -l | tr -d ' ' || echo "0")
    post_status "running" "upload" "Walk complete: $BEFORE_COUNT → $AFTER_COUNT beliefs"

    upload_db
    report_complete "{\"before_count\":$BEFORE_COUNT,\"after_count\":$AFTER_COUNT}"
    post_status "completed" "done" "Walk-commits complete: $BEFORE_COUNT → $AFTER_COUNT beliefs"
}

# ═══════════════════════════════════════════
# Task: diary-update
# ═══════════════════════════════════════════

run_diary_update() {
    post_status "running" "init" "Starting diary update"

    ENTRIES_DIR="$WORK_DIR/entries"
    if [ ! -d "$ENTRIES_DIR" ]; then
        fail "No entries/ directory found in workspace"
    fi

    ENTRY_COUNT=$(find "$ENTRIES_DIR" -type f -name '*.md' | wc -l | tr -d ' ')
    if [ "$ENTRY_COUNT" -eq 0 ]; then
        fail "No markdown entries found in entries/"
    fi

    download_db

    cd "$WORK_DIR"
    reasonsforge forge init 2>/dev/null || true

    BEFORE_COUNT=$(reasonsforge list 2>/dev/null | wc -l | tr -d ' ' || echo "0")

    post_status "running" "extract" "Extracting beliefs from $ENTRY_COUNT entries (model=$MODEL)"

    DIARY_ARGS="--input-dir $ENTRIES_DIR --model $MODEL --parallel $PARALLEL"
    if [ -n "$DIARY_ALL" ]; then
        DIARY_ARGS="$DIARY_ARGS --all"
    fi

    reasonsforge diary update $DIARY_ARGS 2>&1 | while IFS= read -r line; do
        echo "$line"
        case "$line" in
            *"Processing"*) post_status "running" "extract" "$line" ;;
            *"Proposing"*)  post_status "running" "propose" "$line" ;;
            *"Accepted"*)   post_status "running" "accept" "$line" ;;
            *"Deriving"*)   post_status "running" "derive" "$line" ;;
        esac
    done

    AFTER_COUNT=$(reasonsforge list 2>/dev/null | wc -l | tr -d ' ' || echo "0")
    post_status "running" "upload" "Diary update complete: $BEFORE_COUNT → $AFTER_COUNT beliefs"

    upload_db
    report_complete "{\"before_count\":$BEFORE_COUNT,\"after_count\":$AFTER_COUNT,\"entries\":$ENTRY_COUNT}"
    post_status "completed" "done" "Diary update complete: $BEFORE_COUNT → $AFTER_COUNT beliefs"
}

# ═══════════════════════════════════════════
# Task: project-track
# ═══════════════════════════════════════════

run_project_track() {
    post_status "running" "init" "Starting project track"

    download_db

    cd "$WORK_DIR"
    reasonsforge forge init 2>/dev/null || true

    BEFORE_COUNT=$(reasonsforge list 2>/dev/null | wc -l | tr -d ' ' || echo "0")

    post_status "running" "track" "Tracking issues (model=$MODEL)"

    TRACK_ARGS="--model $MODEL --parallel $PARALLEL"
    if [ "$FORCE" = "true" ] || [ "$FORCE" = "1" ] || [ "$FORCE" = "True" ]; then
        TRACK_ARGS="$TRACK_ARGS --force"
    fi
    if [ "$NO_DERIVE" = "true" ] || [ "$NO_DERIVE" = "1" ] || [ "$NO_DERIVE" = "True" ]; then
        TRACK_ARGS="$TRACK_ARGS --no-derive"
    fi
    if [ "$WALK" = "true" ] || [ "$WALK" = "1" ] || [ "$WALK" = "True" ]; then
        TRACK_ARGS="$TRACK_ARGS --walk"
        if [ -n "$WALK_DEPTH" ] && [ "$WALK_DEPTH" != "0" ]; then
            TRACK_ARGS="$TRACK_ARGS --walk-depth $WALK_DEPTH"
        fi
        if [ -n "$ALLOWED_PROJECTS" ]; then
            TRACK_ARGS="$TRACK_ARGS --allowed-projects $ALLOWED_PROJECTS"
        fi
    fi

    reasonsforge project track $TRACK_ARGS 2>&1 | while IFS= read -r line; do
        echo "$line"
        case "$line" in
            *"Fetching"*)   post_status "running" "fetch" "$line" ;;
            *"Analyzing"*)  post_status "running" "analyze" "$line" ;;
            *"Proposing"*)  post_status "running" "propose" "$line" ;;
            *"Accepted"*)   post_status "running" "accept" "$line" ;;
            *"Deriving"*)   post_status "running" "derive" "$line" ;;
        esac
    done

    AFTER_COUNT=$(reasonsforge list 2>/dev/null | wc -l | tr -d ' ' || echo "0")
    post_status "running" "upload" "Project track complete: $BEFORE_COUNT → $AFTER_COUNT beliefs"

    upload_db
    report_complete "{\"before_count\":$BEFORE_COUNT,\"after_count\":$AFTER_COUNT}"
    post_status "completed" "done" "Project track complete: $BEFORE_COUNT → $AFTER_COUNT beliefs"
}

# ═══════════════════════════════════════════
# Task: explore-propose-accept
# ═══════════════════════════════════════════

run_explore_propose_accept() {
    post_status "running" "init" "Starting explore-propose-accept"

    REPO_DIR="/home/forge/repo"
    NO_PRUNE="${NO_PRUNE:-}"
    DESCRIPTION="${DESCRIPTION:-}"
    LIMIT="${LIMIT:-0}"
    ROUNDS="${ROUNDS:-1}"

    if [ ! -d "$REPO_DIR/.git" ]; then
        fail "No repo mounted at $REPO_DIR"
    fi

    download_db

    cd "$WORK_DIR"
    reasonsforge forge init 2>/dev/null || true

    # Initialize code tracking if not already set up
    INIT_ARGS="--repo $REPO_DIR"
    if [ -n "$DESCRIPTION" ]; then
        INIT_ARGS="$INIT_ARGS --description $DESCRIPTION"
    fi
    reasonsforge code init $INIT_ARGS 2>/dev/null || true

    BEFORE_COUNT=$(reasonsforge --db "$DB_PATH" list 2>/dev/null | wc -l | tr -d ' ' || echo "0")

    # Scan for new topics
    post_status "running" "scan" "Scanning repo for topics"
    reasonsforge code scan --repo "$REPO_DIR" --model "$MODEL" 2>&1

    # Prune irrelevant topics (unless disabled)
    if [ "$NO_PRUNE" = "true" ] || [ "$NO_PRUNE" = "1" ] || [ "$NO_PRUNE" = "True" ]; then
        echo "Skipping prune (NO_PRUNE set)"
    else
        post_status "running" "prune" "Pruning irrelevant topics"
        reasonsforge code topics prune --model "$MODEL" 2>&1 || true
    fi

    # Explore → propose → accept loop
    post_status "running" "explore" "Exploring topics (model=$MODEL, parallel=$PARALLEL)"
    EPA_ARGS="--repo $REPO_DIR --model $MODEL --parallel $PARALLEL --rounds $ROUNDS"
    if [ "$LIMIT" != "0" ] && [ -n "$LIMIT" ]; then
        EPA_ARGS="$EPA_ARGS --limit $LIMIT"
    fi

    reasonsforge code explore-propose-accept $EPA_ARGS 2>&1 | while IFS= read -r line; do
        echo "$line"
        case "$line" in
            *"Explore"*)  post_status "running" "explore" "$line" ;;
            *"Propose"*)  post_status "running" "propose" "$line" ;;
            *"Accept"*)   post_status "running" "accept" "$line" ;;
        esac
    done

    # Derive reasoning chains
    if [ "$NO_DERIVE" = "true" ] || [ "$NO_DERIVE" = "1" ] || [ "$NO_DERIVE" = "True" ]; then
        echo "Skipping derive (NO_DERIVE set)"
    else
        post_status "running" "derive" "Deriving reasoning chains"
        reasonsforge code derive --model "$MODEL" 2>&1
    fi

    AFTER_COUNT=$(reasonsforge --db "$DB_PATH" list 2>/dev/null | wc -l | tr -d ' ' || echo "0")
    post_status "running" "upload" "Pipeline complete: $BEFORE_COUNT → $AFTER_COUNT beliefs"

    upload_db
    report_complete "{\"before_count\":$BEFORE_COUNT,\"after_count\":$AFTER_COUNT}"
    post_status "completed" "done" "Explore-propose-accept complete: $BEFORE_COUNT → $AFTER_COUNT beliefs"
}

# ═══════════════════════════════════════════
# Task: code-forge
# ═══════════════════════════════════════════

run_code_forge() {
    post_status "running" "init" "Starting code-forge"

    REPO_DIR="/home/forge/repo"
    DESCRIPTION="${DESCRIPTION:-}"
    LIMIT="${LIMIT:-500}"
    ROUNDS="${ROUNDS:-1}"
    MODE="${MODE:-discover}"
    SEED_REPO="${SEED_REPO:-}"

    if [ ! -d "$REPO_DIR/.git" ]; then
        fail "No repo mounted at $REPO_DIR"
    fi

    download_db

    cd "$WORK_DIR"
    reasonsforge forge init 2>/dev/null || true

    # Seed from existing domain repo if specified
    if [ -n "$SEED_REPO" ]; then
        if [ ! -f "$DB_PATH" ]; then
            post_status "running" "seed" "Seeding from $SEED_REPO"
            SEED_DIR="/tmp/seed-domain"
            if [ -n "$GH_TOKEN" ]; then
                SEED_CLONE_URL=$(echo "$SEED_REPO" | sed "s|https://|https://${GH_TOKEN}@|")
                git clone --depth 1 "$SEED_CLONE_URL" "$SEED_DIR"
            else
                git clone --depth 1 "$SEED_REPO" "$SEED_DIR"
            fi
            if [ -f "$SEED_DIR/network.json" ]; then
                cp "$SEED_DIR/network.json" "$WORK_DIR/network.json"
                reasonsforge --db "$DB_PATH" import-json "$WORK_DIR/network.json"
                echo "Seeded from $SEED_REPO"
            fi
            rm -rf "$SEED_DIR"
        fi
    fi

    BEFORE_COUNT=$(reasonsforge --db "$DB_PATH" list 2>/dev/null | wc -l | tr -d ' ' || echo "0")

    post_status "running" "analyze" "Running code analysis (model=$MODEL, mode=$MODE)"

    ANALYZE_ARGS="--repo $REPO_DIR --model $MODEL --parallel $PARALLEL --rounds $ROUNDS --limit $LIMIT"
    if [ -n "$DESCRIPTION" ]; then
        ANALYZE_ARGS="$ANALYZE_ARGS --domain $DESCRIPTION"
    fi
    if [ -n "$MODE" ]; then
        ANALYZE_ARGS="$ANALYZE_ARGS --mode $MODE"
    fi

    reasonsforge code analyze $ANALYZE_ARGS 2>&1 | while IFS= read -r line; do
        echo "$line"
        case "$line" in
            *"Scan"*)     post_status "running" "scan" "$line" ;;
            *"Explor"*)   post_status "running" "explore" "$line" ;;
            *"Propos"*)   post_status "running" "propose" "$line" ;;
            *"Accept"*)   post_status "running" "accept" "$line" ;;
            *"Deriv"*)    post_status "running" "derive" "$line" ;;
            *"Review"*)   post_status "running" "review" "$line" ;;
            *"Dedup"*)    post_status "running" "dedup" "$line" ;;
        esac
    done

    AFTER_COUNT=$(reasonsforge --db "$DB_PATH" list 2>/dev/null | wc -l | tr -d ' ' || echo "0")
    post_status "running" "upload" "Code forge complete: $BEFORE_COUNT → $AFTER_COUNT beliefs"

    upload_db
    report_complete "{\"before_count\":$BEFORE_COUNT,\"after_count\":$AFTER_COUNT}"
    post_status "completed" "done" "Code forge complete: $BEFORE_COUNT → $AFTER_COUNT beliefs"
}

# ═══════════════════════════════════════════
# Task: file-issues
# ═══════════════════════════════════════════

run_file_issues() {
    post_status "running" "init" "Starting file-issues"

    REPO_DIR="/home/forge/repo"
    REPO_SLUG="${REPO_SLUG:-}"
    PLATFORM="${PLATFORM:-}"
    SKIP_CONFIRM="${SKIP_CONFIRM:-}"
    NO_NEGATIVE="${NO_NEGATIVE:-}"
    DRY_RUN="${DRY_RUN:-}"

    if [ ! -d "$REPO_DIR/.git" ]; then
        fail "No repo mounted at $REPO_DIR"
    fi

    download_db

    if [ ! -f "$DB_PATH" ]; then
        fail "No reasons.db available for file-issues"
    fi

    cd "$WORK_DIR"
    reasonsforge forge init 2>/dev/null || true

    # Initialize code tracking if not already set up
    reasonsforge code init --repo "$REPO_DIR" 2>/dev/null || true

    post_status "running" "file-issues" "Filing issues (model=$MODEL)"

    FI_ARGS="--model $MODEL --output $DB_PATH"
    if [ -n "$REPO_SLUG" ]; then
        FI_ARGS="$FI_ARGS --repo-slug $REPO_SLUG"
    fi
    if [ -n "$PLATFORM" ]; then
        FI_ARGS="$FI_ARGS --platform $PLATFORM"
    fi
    if [ "$SKIP_CONFIRM" = "true" ] || [ "$SKIP_CONFIRM" = "1" ] || [ "$SKIP_CONFIRM" = "True" ]; then
        FI_ARGS="$FI_ARGS --skip-confirm"
    fi
    if [ "$NO_NEGATIVE" = "true" ] || [ "$NO_NEGATIVE" = "1" ] || [ "$NO_NEGATIVE" = "True" ]; then
        FI_ARGS="$FI_ARGS --no-negative"
    fi
    if [ "$DRY_RUN" = "true" ] || [ "$DRY_RUN" = "1" ] || [ "$DRY_RUN" = "True" ]; then
        FI_ARGS="$FI_ARGS --dry-run"
    fi

    reasonsforge code file-issues $FI_ARGS 2>&1 | while IFS= read -r line; do
        echo "$line"
        case "$line" in
            *"Found"*)      post_status "running" "scan" "$line" ;;
            *"Confirming"*) post_status "running" "confirm" "$line" ;;
            *"Filing"*)     post_status "running" "filing" "$line" ;;
            *"Filed"*)      post_status "running" "filing" "$line" ;;
            *"OK "*)        post_status "running" "filing" "$line" ;;
        esac
    done

    post_status "completed" "done" "File-issues complete"
}

# ═══════════════════════════════════════════
# Task: code-review
# ═══════════════════════════════════════════

run_code_review() {
    post_status "running" "init" "Starting code-review"

    REPO_DIR="${REPO_DIR:-/home/forge/repo}"
    REVIEW_OUTPUT_DIR="$WORK_DIR/review-output"
    mkdir -p "$REVIEW_OUTPUT_DIR"

    if [ ! -d "$REPO_DIR/.git" ]; then
        fail "No repo mounted at $REPO_DIR"
    fi

    download_db

    cd "$WORK_DIR"
    reasonsforge forge init 2>/dev/null || true

    # Extract review config from TASK_CONFIG
    REVIEW_PR=""
    REVIEW_BRANCH=""
    REVIEW_BASE="main"
    REVIEW_GITHUB_ISSUE=""
    REVIEW_COMMENT=""
    REVIEW_MAX_ITERATIONS=""
    REVIEW_OUTPUT_FORMAT=""
    REVIEW_RUN_TESTS=""
    REVIEW_FIXING_BELIEFS=""

    if [ -n "$TASK_CONFIG" ]; then
        REVIEW_PR=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('pr', ''))
" 2>/dev/null || true)

        REVIEW_BRANCH=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('branch', ''))
" 2>/dev/null || true)

        REVIEW_BASE=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('base', 'main'))
" 2>/dev/null || true)

        REVIEW_GITHUB_ISSUE=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('github_issue', ''))
" 2>/dev/null || true)

        REVIEW_COMMENT=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('comment', ''))
" 2>/dev/null || true)

        REVIEW_MAX_ITERATIONS=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('max_iterations', ''))
" 2>/dev/null || true)

        REVIEW_OUTPUT_FORMAT=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('output', ''))
" 2>/dev/null || true)

        REVIEW_RUN_TESTS=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('run_tests', ''))
" 2>/dev/null || true)

        REVIEW_FIXING_BELIEFS=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
beliefs = cfg.get('fixing_beliefs', [])
print('\n'.join(beliefs))
" 2>/dev/null || true)
    fi

    REVIEW_ARGS="--repo $REPO_DIR --model $MODEL --output-dir $REVIEW_OUTPUT_DIR"
    if [ -n "$REVIEW_PR" ]; then
        REVIEW_ARGS="$REVIEW_ARGS --pr $REVIEW_PR"
    fi
    if [ -n "$REVIEW_BRANCH" ]; then
        REVIEW_ARGS="$REVIEW_ARGS --branch $REVIEW_BRANCH"
    fi
    if [ -n "$REVIEW_BASE" ]; then
        REVIEW_ARGS="$REVIEW_ARGS --base $REVIEW_BASE"
    fi
    if [ -n "$REVIEW_GITHUB_ISSUE" ]; then
        REVIEW_ARGS="$REVIEW_ARGS --github-issue $REVIEW_GITHUB_ISSUE"
    fi
    if [ "$REVIEW_COMMENT" = "true" ] || [ "$REVIEW_COMMENT" = "1" ] || [ "$REVIEW_COMMENT" = "True" ]; then
        REVIEW_ARGS="$REVIEW_ARGS --comment"
    fi
    if [ -n "$REVIEW_MAX_ITERATIONS" ]; then
        REVIEW_ARGS="$REVIEW_ARGS --max-iterations $REVIEW_MAX_ITERATIONS"
    fi
    if [ -n "$REVIEW_OUTPUT_FORMAT" ]; then
        REVIEW_ARGS="$REVIEW_ARGS --output $REVIEW_OUTPUT_FORMAT"
    fi
    if [ "$REVIEW_RUN_TESTS" = "true" ] || [ "$REVIEW_RUN_TESTS" = "1" ] || [ "$REVIEW_RUN_TESTS" = "True" ]; then
        REVIEW_ARGS="$REVIEW_ARGS --run-tests"
    fi
    if [ -f "$DB_PATH" ]; then
        REVIEW_ARGS="$REVIEW_ARGS --reasons-db $DB_PATH"
    fi
    if [ -n "$REVIEW_FIXING_BELIEFS" ]; then
        while IFS= read -r belief_id; do
            if [ -n "$belief_id" ]; then
                REVIEW_ARGS="$REVIEW_ARGS --fixing-belief $belief_id"
            fi
        done <<< "$REVIEW_FIXING_BELIEFS"
    fi
    CI_STATUS_PATH="$WORK_DIR/ci-status.md"
    if [ -f "$CI_STATUS_PATH" ]; then
        REVIEW_ARGS="$REVIEW_ARGS --ci-status-file $CI_STATUS_PATH"
        echo "[$(date +%H:%M:%S)] Using pre-fetched CI status"
    fi

    post_status "running" "review" "Running code review (model=$MODEL)"

    cd "$REPO_DIR"
    # Exit codes 0/1/2 are valid gate verdicts (PASS/CONCERN/BLOCK), not errors
    set +eE
    reasonsforge code review $REVIEW_ARGS 2>&1 | while IFS= read -r line; do
        echo "$line"
        case "$line" in
            *"Fetching"*)       post_status "running" "fetch" "$line" ;;
            *"observation"*)    post_status "running" "observe" "$line" ;;
            *"Observation"*)    post_status "running" "observe" "$line" ;;
            *"Running review"*) post_status "running" "review" "$line" ;;
            *"Iteration"*)      post_status "running" "review" "$line" ;;
            *"Saved report"*)   post_status "running" "report" "$line" ;;
            *"beliefs"*)        post_status "running" "beliefs" "$line" ;;
            *"Auto-"*)          post_status "running" "observe" "$line" ;;
        esac
    done
    REVIEW_EXIT=${PIPESTATUS[0]}
    set -eE

    case "$REVIEW_EXIT" in
        0) VERDICT="PASS" ;;
        1) VERDICT="CONCERN" ;;
        2) VERDICT="BLOCK" ;;
        *) fail "Code review failed with unexpected exit code $REVIEW_EXIT" ;;
    esac

    REPORT_FILE="$REVIEW_OUTPUT_DIR/report.md"
    RESULT_JSON="{\"verdict\":\"$VERDICT\",\"exit_code\":$REVIEW_EXIT}"

    if [ -f "$REPORT_FILE" ]; then
        RESULT_JSON=$(python3 -c "
import sys, json
report = open(sys.argv[1]).read()
print(json.dumps({'verdict': sys.argv[2], 'exit_code': int(sys.argv[3]), 'report': report}))
" "$REPORT_FILE" "$VERDICT" "$REVIEW_EXIT")
    fi

    report_complete "$RESULT_JSON"
    post_status "completed" "done" "Code review complete: $VERDICT"
}

# ═══════════════════════════════════════════
# Task: cluster-derive
# ═══════════════════════════════════════════

run_cluster_derive() {
    post_status "running" "init" "Starting cluster-derive"

    download_db

    if [ ! -f "$DB_PATH" ]; then
        fail "No reasons.db available for cluster-derive"
    fi

    extract_domain_desc

    cd "$WORK_DIR"
    reasonsforge forge init 2>/dev/null || true

    BEFORE_COUNT=$(reasonsforge --db "$DB_PATH" list 2>/dev/null | wc -l | tr -d ' ' || echo "0")

    ROUNDS="${ROUNDS:-1}"
    MAX_DERIVE="${MAX_DERIVE:-10}"
    WORKERS="${WORKERS:-4}"
    MIN_SIZE="${MIN_SIZE:-15}"
    MAX_SIZE="${MAX_SIZE:-}"
    LIMIT="${LIMIT:-}"

    CLUSTERS_FILE="$WORK_DIR/clusters.json"

    # Discover clusters if no clusters.json exists
    if [ ! -f "$CLUSTERS_FILE" ]; then
        post_status "running" "discover" "Discovering clusters"
        reasonsforge cluster discover --db "$DB_PATH" --save 2>&1 | while IFS= read -r line; do
            echo "$line"
            case "$line" in
                *"clusters"*) post_status "running" "discover" "$line" ;;
            esac
        done

        if [ ! -f "$CLUSTERS_FILE" ]; then
            fail "Cluster discovery did not produce clusters.json"
        fi
    fi

    CLUSTER_COUNT=$(python3 -c "
import json
data = json.load(open('$CLUSTERS_FILE'))
print(len(data.get('clusters', [])))
" 2>/dev/null || echo "0")
    post_status "running" "discover" "Found $CLUSTER_COUNT clusters"

    # Build batch-derive args
    BATCH_ARGS="--db $DB_PATH --model $MODEL --rounds $ROUNDS --max-derive-rounds $MAX_DERIVE"
    BATCH_ARGS="$BATCH_ARGS --workers $WORKERS --min-size $MIN_SIZE"
    BATCH_ARGS="$BATCH_ARGS --work-dir $WORK_DIR/cluster-work --clusters-file $CLUSTERS_FILE"
    if [ -n "$MAX_SIZE" ]; then
        BATCH_ARGS="$BATCH_ARGS --max-size $MAX_SIZE"
    fi
    if [ -n "$LIMIT" ]; then
        BATCH_ARGS="$BATCH_ARGS --limit $LIMIT"
    fi

    post_status "running" "derive" "Running cluster batch-derive (model=$MODEL, workers=$WORKERS)"

    reasonsforge cluster batch-derive $BATCH_ARGS 2>&1 | while IFS= read -r line; do
        echo "$line"
        case "$line" in
            *" OK "*)       post_status "running" "derive" "$line" ;;
            *"FAILED"*)     post_status "running" "derive" "$line" ;;
            *"Phase 2"*)    post_status "running" "merge" "$line" ;;
            *"new beliefs"*)post_status "running" "merge" "$line" ;;
            *"Complete"*)   post_status "running" "complete" "$line" ;;
        esac
    done

    AFTER_COUNT=$(reasonsforge --db "$DB_PATH" list 2>/dev/null | wc -l | tr -d ' ' || echo "0")
    post_status "running" "upload" "Cluster derive complete: $BEFORE_COUNT → $AFTER_COUNT beliefs"

    upload_db
    report_complete "{\"before_count\":$BEFORE_COUNT,\"after_count\":$AFTER_COUNT}"
    post_status "completed" "done" "Cluster derive complete: $BEFORE_COUNT → $AFTER_COUNT beliefs"
}

# ═══════════════════════════════════════════
# Task: pr-review
# ═══════════════════════════════════════════

run_pr_review() {
    post_status "running" "init" "Starting pr-review"

    if [ -z "$TASK_CONFIG" ]; then
        fail "pr-review requires TASK_CONFIG with at least 'pr' and 'repo'"
    fi

    PR_NUMBER=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('pr', ''))
" 2>/dev/null || true)

    PR_REPO=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('repo', ''))
" 2>/dev/null || true)

    PR_POST_COMMENT=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('post_comment', True))
" 2>/dev/null || true)

    PR_RUN_BELIEFS=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('run_beliefs', True))
" 2>/dev/null || true)

    PR_EXPERT_REPO=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('expert_repo', ''))
" 2>/dev/null || true)

    PR_OUTPUT_DIR=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('output_dir', ''))
" 2>/dev/null || true)

    if [ -z "$PR_NUMBER" ] || [ -z "$PR_REPO" ]; then
        fail "pr-review requires 'pr' (number) and 'repo' (owner/name) in TASK_CONFIG"
    fi

    if [ -z "$GITHUB_TOKEN" ]; then
        fail "pr-review requires GITHUB_TOKEN"
    fi

    export GH_TOKEN="$GITHUB_TOKEN"

    REVIEW_ARGS=("$PR_REPO#$PR_NUMBER")
    REVIEW_ARGS+=(--model "$MODEL")

    if [ -n "$PR_EXPERT_REPO" ] && [ "$PR_RUN_BELIEFS" != "False" ] && [ "$PR_RUN_BELIEFS" != "false" ] && [ "$PR_RUN_BELIEFS" != "0" ]; then
        REVIEW_ARGS+=(--expert-repo "$PR_EXPERT_REPO")
    else
        REVIEW_ARGS+=(--no-beliefs)
    fi

    if [ "$PR_POST_COMMENT" = "False" ] || [ "$PR_POST_COMMENT" = "false" ] || [ "$PR_POST_COMMENT" = "0" ]; then
        REVIEW_ARGS+=(--no-comment)
    fi

    if [ -n "$PR_OUTPUT_DIR" ]; then
        REVIEW_ARGS+=(-d "$PR_OUTPUT_DIR")
    else
        REVIEW_ARGS+=(-d "$WORK_DIR/review-output")
    fi

    post_status "running" "review" "Reviewing PR #$PR_NUMBER on $PR_REPO"

    set +eE
    reasonsforge code review-pr "${REVIEW_ARGS[@]}" 2>&1 | while IFS= read -r line; do
        echo "$line"
        case "$line" in
            *"clone"*|*"Clone"*)    post_status "running" "clone" "$line" ;;
            *"CI"*|*"check"*)       post_status "running" "ci" "$line" ;;
            *"belief"*|*"search"*)  post_status "running" "beliefs" "$line" ;;
            *"review"*|*"Review"*)  post_status "running" "review" "$line" ;;
            *"comment"*|*"Comment"*) post_status "running" "comment" "$line" ;;
        esac
    done
    REVIEW_EXIT=${PIPESTATUS[0]}
    set -eE

    if [ "$REVIEW_EXIT" -ne 0 ]; then
        fail "review-pr exited with code $REVIEW_EXIT"
    fi

    post_status "completed" "done" "PR review complete for #$PR_NUMBER"
}

# ═══════════════════════════════════════════
# Task: triage-issue
# ═══════════════════════════════════════════

run_triage_issue() {
    post_status "running" "init" "Starting triage-issue"

    if [ -z "$TASK_CONFIG" ]; then
        fail "triage-issue requires TASK_CONFIG with at least 'issue' and 'repo'"
    fi

    ISSUE_NUMBER=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('issue', ''))
" 2>/dev/null || true)

    ISSUE_REPO=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('repo', ''))
" 2>/dev/null || true)

    ISSUE_EXPERT_REPO=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('expert_repo', ''))
" 2>/dev/null || true)

    ISSUE_POST_COMMENT=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('post_comment', True))
" 2>/dev/null || true)

    ISSUE_AUTO_CLOSE=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('auto_close', False))
" 2>/dev/null || true)

    if [ -z "$ISSUE_NUMBER" ] || [ -z "$ISSUE_REPO" ]; then
        fail "triage-issue requires 'issue' (number) and 'repo' (owner/name) in TASK_CONFIG"
    fi

    if [ -z "$GITHUB_TOKEN" ]; then
        fail "triage-issue requires GITHUB_TOKEN"
    fi

    export GH_TOKEN="$GITHUB_TOKEN"

    TRIAGE_ARGS=("$ISSUE_REPO#$ISSUE_NUMBER")
    TRIAGE_ARGS+=(--model "$MODEL")
    TRIAGE_ARGS+=(--repo-slug "$ISSUE_REPO")

    if [ -n "$ISSUE_EXPERT_REPO" ]; then
        TRIAGE_ARGS+=(--expert-repo "$ISSUE_EXPERT_REPO")

        # Clone expert repo for local belief access
        EXPERT_DIR="/home/forge/expert"
        if gh repo clone "$ISSUE_EXPERT_REPO" "$EXPERT_DIR" 2>&1; then
            echo "[$(date +%H:%M:%S)] Cloned expert repo $ISSUE_EXPERT_REPO"
            if [ -d "$EXPERT_DIR" ]; then
                TRIAGE_ARGS+=(--expert-dir "$EXPERT_DIR")
            fi
        else
            echo "[$(date +%H:%M:%S)] [warn] Failed to clone expert repo $ISSUE_EXPERT_REPO"
        fi
    fi

    if [ "$ISSUE_POST_COMMENT" = "True" ] || [ "$ISSUE_POST_COMMENT" = "true" ] || [ "$ISSUE_POST_COMMENT" = "1" ]; then
        TRIAGE_ARGS+=(--comment)
    fi

    if [ "$ISSUE_AUTO_CLOSE" = "True" ] || [ "$ISSUE_AUTO_CLOSE" = "true" ] || [ "$ISSUE_AUTO_CLOSE" = "1" ]; then
        TRIAGE_ARGS+=(--auto-close)
    fi

    post_status "running" "triage" "Triaging issue #$ISSUE_NUMBER on $ISSUE_REPO"

    set +eE
    reasonsforge code triage-issue "${TRIAGE_ARGS[@]}" 2>&1 | while IFS= read -r line; do
        echo "$line"
        case "$line" in
            *"belief"*|*"Belief"*)   post_status "running" "beliefs" "$line" ;;
            *"iteration"*)           post_status "running" "triage" "$line" ;;
            *"verdict"*|*"Verdict"*) post_status "running" "verdict" "$line" ;;
        esac
    done
    TRIAGE_EXIT=${PIPESTATUS[0]}
    set -eE

    if [ "$TRIAGE_EXIT" -ne 0 ]; then
        fail "triage-issue exited with code $TRIAGE_EXIT"
    fi

    post_status "completed" "done" "Triage complete for issue #$ISSUE_NUMBER"
}

# ═══════════════════════════════════════════
# Task: fix-issue
# ═══════════════════════════════════════════

run_fix_issue() {
    post_status "running" "init" "Starting fix-issue"

    if [ -z "$TASK_CONFIG" ]; then
        fail "fix-issue requires TASK_CONFIG with at least 'issue' and 'repo'"
    fi

    ISSUE_NUMBER=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('issue', ''))
" 2>/dev/null || true)

    ISSUE_REPO=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('repo', ''))
" 2>/dev/null || true)

    ISSUE_EXPERT_REPO=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('expert_repo', ''))
" 2>/dev/null || true)

    ISSUE_MAX_TURNS=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('max_turns', 1000))
" 2>/dev/null || true)

    ISSUE_RUN_REVIEW=$(echo "$TASK_CONFIG" | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
print(cfg.get('review', False))
" 2>/dev/null || true)

    if [ -z "$ISSUE_NUMBER" ] || [ -z "$ISSUE_REPO" ]; then
        fail "fix-issue requires 'issue' (number) and 'repo' (owner/name) in TASK_CONFIG"
    fi

    if [ -z "$GITHUB_TOKEN" ]; then
        fail "fix-issue requires GITHUB_TOKEN"
    fi

    export GH_TOKEN="$GITHUB_TOKEN"

    FIX_ARGS=("$ISSUE_REPO#$ISSUE_NUMBER")
    FIX_ARGS+=(--model "$MODEL")
    FIX_ARGS+=(--max-turns "$ISSUE_MAX_TURNS")

    if [ -n "$ISSUE_EXPERT_REPO" ]; then
        FIX_ARGS+=(--expert-repo "$ISSUE_EXPERT_REPO")
    fi

    if [ "$ISSUE_RUN_REVIEW" = "True" ] || [ "$ISSUE_RUN_REVIEW" = "true" ] || [ "$ISSUE_RUN_REVIEW" = "1" ]; then
        FIX_ARGS+=(--review)
    fi

    post_status "running" "fix" "Fixing issue #$ISSUE_NUMBER on $ISSUE_REPO"

    set +eE
    reasonsforge code fix-issue "${FIX_ARGS[@]}" 2>&1 | while IFS= read -r line; do
        echo "$line"
        case "$line" in
            *"clone"*|*"Clone"*)     post_status "running" "clone" "$line" ;;
            *"branch"*|*"Branch"*)   post_status "running" "branch" "$line" ;;
            *"worker-bee"*|*"turn"*) post_status "running" "fix" "$line" ;;
            *"push"*|*"Push"*)       post_status "running" "push" "$line" ;;
            *"PR"*|*"pull request"*) post_status "running" "pr" "$line" ;;
            *"review"*|*"Review"*)   post_status "running" "review" "$line" ;;
        esac
    done
    FIX_EXIT=${PIPESTATUS[0]}
    set -eE

    if [ "$FIX_EXIT" -ne 0 ]; then
        fail "fix-issue exited with code $FIX_EXIT"
    fi

    post_status "completed" "done" "Fix complete for issue #$ISSUE_NUMBER"
}

# ═══════════════════════════════════════════
# Dispatch
# ═══════════════════════════════════════════

case "$TASK_TYPE" in
    document-forge)
        run_document_forge
        ;;
    derive-review-repair)
        run_derive_review_repair
        ;;
    generate-stories)
        run_generate_stories
        ;;
    walk-commits)
        run_walk_commits
        ;;
    diary-update)
        run_diary_update
        ;;
    project-track)
        run_project_track
        ;;
    explore-propose-accept)
        run_explore_propose_accept
        ;;
    file-issues)
        run_file_issues
        ;;
    code-forge)
        run_code_forge
        ;;
    code-review)
        run_code_review
        ;;
    cluster-derive)
        run_cluster_derive
        ;;
    pr-review)
        run_pr_review
        ;;
    triage-issue)
        run_triage_issue
        ;;
    fix-issue)
        run_fix_issue
        ;;
    *)
        fail "Unknown task type: $TASK_TYPE"
        ;;
esac
