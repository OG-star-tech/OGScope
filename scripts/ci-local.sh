#!/usr/bin/env bash
# 在本机运行 GitHub 工作流的检查，每个任务一个 Docker 容器，任务结束即删除。
# The jobs of .github/workflows/ci.yml and project-independence.yml on this
# machine, each in a Docker container started for the job and removed after it.
#
#   scripts/ci-local.sh                  every job / 全部任务
#   scripts/ci-local.sh lint test-3.12   the jobs named / 指定任务
#   scripts/ci-local.sh --list           the jobs / 列出任务
#   scripts/ci-local.sh -v ...           the jobs' output on the terminal too / 同时输出到终端
#   scripts/ci-local.sh --pull ...       newer base images first / 先更新基础镜像
#   scripts/ci-local.sh --clean          remove the cache volume and the images / 删除缓存卷与镜像
#
# 任务使用磁盘上已跟踪文件的副本：未提交的修改也会被测试（新文件需先 git add），不会写回仓库。
# A job works on a copy of the tracked files as they are on disk, so
# uncommitted changes are tested (a new file once it is git add-ed) and
# nothing is written back. The downloads of Poetry and npm stay in the
# volume ogscope-ci-cache between runs. The Python matrix, Poetry's and
# Node's versions are read from ci.yml.
#
# project-independence checks a clone of the repository, as the workflow's
# checkout sees it, with the working tree's files, and the commits from the
# merge base with $CI_BASE (default origin/develop) to HEAD.
#
# Each job's log is in $CI_LOG_DIR (default: a new directory in /tmp). The
# exit status is 0 only when every job passed.
set -uo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
NAME=ogscope
WORKFLOW=$ROOT/.github/workflows/ci.yml

# 版本取自 ci.yml / The versions ci.yml names.
PYTHONS=$(grep -m1 -E '^\s*python-version: \[' "$WORKFLOW" | grep -oE '[0-9]+\.[0-9]+')
LINT_PYTHON=$(grep -E '^\s*python-version: "[0-9.]+"' "$WORKFLOW" | tail -1 | grep -oE '[0-9]+\.[0-9]+')
POETRY_VERSION=$(grep -m1 -E '^\s*version: [0-9]+\.[0-9]+' "$WORKFLOW" | grep -oE '[0-9]+(\.[0-9]+)+')
NODE_VERSION=$(grep -m1 -E '^\s*node-version:' "$WORKFLOW" | grep -oE '[0-9]+')
[[ -n $PYTHONS && -n $LINT_PYTHON && -n $POETRY_VERSION && -n $NODE_VERSION ]] ||
    { echo "cannot read the Python, Poetry or Node versions from $WORKFLOW" >&2; exit 2; }
JOBS=()
for python in $PYTHONS; do JOBS+=("test-$python"); done
JOBS+=(lint project-independence)

DOCKERFILE=$(cat <<'EOF'
ARG NODE_VERSION
ARG PYTHON
FROM node:${NODE_VERSION}-slim AS node
FROM python:${PYTHON}-slim
ARG POETRY_VERSION
# build-essential: 依赖中有需要编译的原生扩展 / some dependencies build a native extension.
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential git \
 && rm -rf /var/lib/apt/lists/*
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
RUN python -m venv /opt/poetry \
 && /opt/poetry/bin/pip install --no-cache-dir "poetry==$POETRY_VERSION" \
 && ln -s /opt/poetry/bin/poetry /usr/local/bin/poetry
RUN useradd -m -u 1000 ci && install -d -o ci -g ci /work /home/ci/.cache /home/ci/.npm
USER ci
WORKDIR /work
ENV POETRY_VIRTUALENVS_IN_PROJECT=true POETRY_NO_INTERACTION=1 npm_config_cache=/home/ci/.npm
EOF
)

# ci.yml 的 test 任务各步骤 / The steps of ci.yml's test job.
TEST_STEPS='# 副本作为一个提交的仓库，如同 checkout / The copy as a one-commit repository, as a checkout is.
git init -q && git add -A && git -c user.name=ci -c user.email=ci@localhost commit -q -m tree
poetry install --no-interaction --no-root
# 验证配置模板与 tuning 随包交付 / Verify packaged camera configuration
poetry build --format wheel
poetry run python - <<'"'"'PY'"'"'
from pathlib import Path
from zipfile import ZipFile

expected = {
    "deploy/camera/compatibility.env",
    "deploy/camera/isp.env",
    "deploy/camera/picamera2.env",
    "ogscope/platform/hardware/tuning/imx327.json",
    "ogscope/platform/hardware/bcm2835_isp.py",
    "ogscope/domain/camera/white_balance.py",
}
with ZipFile(next(Path("dist").glob("*.whl"))) as archive:
    missing = expected - set(archive.namelist())
assert not missing, f"Missing delivery files / 缺少交付文件: {sorted(missing)}"
PY
python scripts/check_project_independence.py --artifact dist/*.whl
(cd web/spa && npm ci && npm test && npm run build)
poetry run black --check ogscope tests
poetry run ruff check ogscope tests
# 初期允许失败 / allowed to fail, as in ci.yml
poetry run mypy ogscope || echo "mypy failed (allowed, as in ci.yml)"
poetry run pytest --cov=ogscope --cov-report=xml'

LINT_STEPS='poetry install --no-interaction
poetry run ruff check ogscope tests
poetry run black --check ogscope tests'

# 新仓库只取 HEAD 与标签，如同工作流的 checkout / A new repository with HEAD and the tags
# only, as the workflow's checkout has them, then the working tree's files over it.
INDEPENDENCE_STEPS='git config --global --add safe.directory "*"
git init -q /tmp/repo
cd /tmp/repo
git fetch -q --tags /source.git "$HEAD_SHA"
git checkout -q -B "$BRANCH" FETCH_HEAD
tar -xf /tmp/tree.tar
python scripts/check_project_independence.py --commit-range "$RANGE"'

usage() { sed -n '2,/^set -uo/{/^set -uo/d;s/^# \{0,1\}//;p}' "$0"; }

VERBOSE=0
PULL=()
SELECTED=()
for arg in "$@"; do
    case $arg in
    -h|--help) usage; exit 0 ;;
    --list) printf '%s\n' "${JOBS[@]}"; exit 0 ;;
    -v|--verbose) VERBOSE=1 ;;
    --pull) PULL=(--pull --no-cache) ;;
    --clean)
        docker volume rm -f "$NAME-ci-cache" >/dev/null
        docker image ls --format '{{.Repository}}:{{.Tag}}' "$NAME-ci" | xargs -r docker image rm -f >/dev/null
        echo "removed the cache volume and the $NAME-ci images"; exit 0 ;;
    -*) echo "unknown option: $arg" >&2; exit 2 ;;
    *)
        if [[ " ${JOBS[*]} " != *" $arg "* ]]; then
            echo "unknown job: $arg (the jobs: ${JOBS[*]})" >&2; exit 2
        fi
        SELECTED+=("$arg") ;;
    esac
done
(( ${#SELECTED[@]} )) || SELECTED=("${JOBS[@]}")

command -v docker >/dev/null || { echo "docker is needed" >&2; exit 2; }
LOG_DIR=${CI_LOG_DIR:-$(mktemp -d "/tmp/$NAME-ci.XXXXXX")}
mkdir -p "$LOG_DIR"

CONTAINERS=()
cleanup() { for c in "${CONTAINERS[@]}"; do docker rm -f "$c" >/dev/null 2>&1; done; }
trap cleanup EXIT
trap 'echo; echo "interrupted"; exit 130' INT TERM

# 磁盘上的已跟踪文件，tar 流 / The tracked files as they are on disk, as a tar stream.
snapshot() {
    git -C "$ROOT" ls-files -z --cached |
        tar -C "$ROOT" --null --no-recursion --ignore-failed-read -T - -cf - 2>/dev/null
}

elapsed() { printf '%dm%02ds' $(( $1 / 60 )) $(( $1 % 60 )); }

# image PYTHON: 每个 Python 版本构建一次 / built once per Python version and run.
declare -A BUILT=()
image() {
    local python=$1 tag="$NAME-ci:py$1"
    [[ -n ${BUILT[$tag]:-} ]] && return 0
    printf '%-22s ' "image py$python"
    if docker build "${PULL[@]}" -q -t "$tag" --build-arg "PYTHON=$python" \
        --build-arg "POETRY_VERSION=$POETRY_VERSION" --build-arg "NODE_VERSION=$NODE_VERSION" \
        - <<<"$DOCKERFILE" >"$LOG_DIR/image-py$python.log" 2>&1; then
        echo ok; BUILT[$tag]=1
    else
        echo "FAILED (log: $LOG_DIR/image-py$python.log)"; tail -n 30 "$LOG_DIR/image-py$python.log"; return 1
    fi
}

FAILED=()
for name in "${SELECTED[@]}"; do
    options=(-v "$NAME-ci-cache:/home/ci/.cache")
    case $name in
    test-*) python=${name#test-}; steps=$TEST_STEPS ;;
    lint) python=$LINT_PYTHON; steps=$LINT_STEPS ;;
    project-independence)
        python=$LINT_PYTHON; steps=$INDEPENDENCE_STEPS
        # 仓库的 git 目录只读挂载（工作树时为公共目录）/ The git directory, read-only (a worktree's common one).
        common=$(cd "$ROOT" && cd "$(git rev-parse --git-common-dir)" && pwd)
        base=$(git -C "$ROOT" merge-base HEAD "${CI_BASE:-origin/develop}" 2>/dev/null || true)
        branch=$(git -C "$ROOT" branch --show-current)
        options+=(-v "$common:/source.git:ro" -e "HEAD_SHA=$(git -C "$ROOT" rev-parse HEAD)"
                  -e "BRANCH=${branch:-HEAD-local}" -e "RANGE=${base:+$base..}HEAD") ;;
    esac
    image "$python" || { FAILED+=("$name"); continue; }
    container="$NAME-ci-$name-$$"
    CONTAINERS+=("$container")
    log="$LOG_DIR/$name.log"
    start=$SECONDS
    printf '%-22s ' "$name"
    (( VERBOSE )) && echo
    if [[ $name == project-independence ]]; then
        script="set -euo pipefail
cat > /tmp/tree.tar
$steps"
    else
        script="set -euo pipefail
tar -xf - -C /work
$steps"
    fi
    if (( VERBOSE )); then
        snapshot | docker run --rm -i --name "$container" "${options[@]}" \
            "$NAME-ci:py$python" bash -c "$script" 2>&1 | tee "$log"
        rc=${PIPESTATUS[1]}
    else
        snapshot | docker run --rm -i --name "$container" "${options[@]}" \
            "$NAME-ci:py$python" bash -c "$script" >"$log" 2>&1
        rc=${PIPESTATUS[1]}
    fi
    if (( rc == 0 )); then
        echo "ok ($(elapsed $(( SECONDS - start ))))"
    else
        echo "FAILED ($(elapsed $(( SECONDS - start ))), log: $log)"
        (( VERBOSE )) || tail -n 30 "$log" | sed 's/^/    /'
        FAILED+=("$name")
    fi
done

echo
if (( ${#FAILED[@]} )); then
    echo "failed: ${FAILED[*]} (logs in $LOG_DIR)"
    exit 1
fi
echo "all ${#SELECTED[@]} jobs passed (logs in $LOG_DIR)"
