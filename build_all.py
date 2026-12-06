# build_all.py
import os

root = "jira-code-review-mcp"
os.makedirs(root, exist_ok=True)

all_files = {
    "requirements.txt": """python-dotenv
sentence-transformers
qdrant-client
requests
pymysql
fastmcp
""",
    "README.md": """# Jira Story 代码评审 MCP 工具
用途：在 VSCode 中通过 MCP，输入 Jira 工单链接，自动拉取需求、检索相关代码、重排、读取数据库表结构，辅助需求评审。

## 整体流程
1. 手动 git pull，确认代码无冲突
2. 运行 scan_sync_after_pull.py：构建/增量更新代码向量库（Qdrant）
3. 运行 test_all.py：全链路自检
4. VSCode 加载 mcp.json，启动 MCP Server
5. Agent 使用提示词调用工具，输出评审结果

## 依赖
python 3.10+
Qdrant 本地服务（默认 127.0.0.1:6333）

## 配置
修改 .env：
- Jira 地址、邮箱、token、验收字段
- CODE_ROOT：业务代码绝对路径
- 数据库只读账号（强烈建议只读账号）
- 日志、权限开关

## 文件说明
- logger_util.py：统一日志，控制台 + app.log
- security_check.py：权限校验（Jira 401/403、拦截高危 SQL）
- scan_sync_after_pull.py：代码切片、向量化、增量同步到 Qdrant，独立脚本
- jira_client.py：拉取工单，ADF 转纯文本
- db_schema_client.py：读取表结构，双重只读校验
- code_index.py：向量召回
- rerank_eval.py：交叉编码器重排、召回率评估函数
- server.py：MCP 主服务，对外暴露 3 个工具
- test_all.py：一键自检，部署前验证连通性
- mcp.json：VSCode MCP 配置

## 启动顺序
1. 启动 Qdrant
2. 配置 .env
3. python scan_sync_after_pull.py
4. python test_all.py
5. VSCode 配置 mcp.json，MCP 自动拉起 server.py
6. 提示词：
你现在做需求评审。
1. 调用 fetch_jira_story 拿到 story + subtask。
2. 提取需求、验收标准、边界场景。
3. 调用 search_related_code 找相关代码。
4. 调用 get_database_schema 核对表结构。
输出三部分：
【需求缺陷清单】缺失验收条件、歧义、遗漏异常、依赖不明。
【建议代码变更】文件路径、新增/修改函数简述。
【数据库变更建议】新增字段、索引、表。

## 生产注意事项
1. 数据库必须使用只读账号，DB_READONLY_CHECK 保持开启
2. Jira Token 权限最小化，只允许读取工单
3. 不要把 .env 提交到 git
4. app.log 会持续输出，生产可以配置日志轮转
5. 向量模型、重排模型首次运行会自动下载，提前在内网环境准备好模型缓存
6. 索引脚本建议在代码合并后手动执行，不要自动定时跑
""",
    ".env": """# Jira
JIRA_BASE_URL=https://xxx.公司内网.com
JIRA_TOKEN=xxx
JIRA_EMAIL=xxx@xxx.com
JIRA_ACCEPTANCE_FIELD=customfield_12345

# 本地代码根目录
CODE_ROOT=/your/local/project

# Qdrant
QDRANT_HOST=127.0.0.1
QDRANT_PORT=6333

# 数据库只读账号
DB_HOST=127.0.0.1
DB_USER=readonly
DB_PASS=xxx
DB_NAME=xxx
DB_TIMEOUT=10
DB_READONLY_CHECK=true

# 日志
LOG_FILE=app.log
LOG_LEVEL=INFO
""",
    "mcp.json": """{
  "mcpServers": {
    "jira-code-review": {
      "command": "python",
      "args": ["/absolute/path/server.py"],
      "envFile": "/absolute/path/.env"
    }
  }
}
""",
    "logger_util.py": """import logging
import os
from dotenv import load_dotenv

load_dotenv()
LOG_PATH = os.getenv("LOG_FILE", "app.log")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

level_map = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR
}

log_level = level_map.get(LOG_LEVEL, logging.INFO)

logger = logging.getLogger("jira_code_review")
logger.setLevel(log_level)

formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

console_handler = logging.StreamHandler()
console_handler.setFormatter(formatter)
file_handler = logging.FileHandler(LOG_PATH, encoding="utf-8")
file_handler.setFormatter(formatter)

logger.addHandler(console_handler)
logger.addHandler(file_handler)
""",
    "security_check.py": """from logger_util import logger

def check_db_readonly_sql(sql: str) -> bool:
    forbidden = {"alter", "drop", "delete", "insert", "update", "truncate", "create"}
    lower_sql = sql.strip().lower()
    for keyword in forbidden:
        if keyword in lower_sql:
            logger.error(f"高危 SQL 拦截：{keyword}，sql={sql}")
            return False
    return True

def check_jira_response_status(resp):
    if resp.status_code == 401:
        logger.error("Jira 401：账号/Token 认证失败")
        raise PermissionError("Jira 认证失败，请核对邮箱和 Token")
    if resp.status_code == 403:
        logger.error("Jira 403：该账号没有访问这个 issue 的权限")
        raise PermissionError("Jira 无权限访问该工单")
    return True
""",
    "scan_sync_after_pull.py": """import os
import json
import uuid
from pathlib import Path
import subprocess
from sentence_transformers import SentenceTransformer
from qdrant_client import QdrantClient
from qdrant_client.models import PointStruct, VectorParams, Distance
from dotenv import load_dotenv
from logger_util import logger

load_dotenv()

CODE_ROOT = os.getenv("CODE_ROOT")
COLLECTION_NAME = "code_snippets"
EMBED_MODEL_NAME = "all-MiniLM-L6-v2"
VECTOR_SIZE = 384
CHUNK_SIZE = 1000
CHUNK_OVERLAP = 200

SKIP_DIRS = {"node_modules", ".git", "dist", "build", "venv", ".venv"}
SKIP_EXT = {".png", ".jpg", ".gif", ".zip", ".tar", ".gz", ".log", ".pdf"}
STATE_FILE = Path("index_state.json")

if not CODE_ROOT:
    logger.error("CODE_ROOT 环境变量不能为空，请检查 .env")
    raise RuntimeError("CODE_ROOT 环境变量不能为空，请检查 .env")

model = SentenceTransformer(EMBED_MODEL_NAME)
qdrant = QdrantClient(
    host=os.getenv("QDRANT_HOST", "127.0.0.1"),
    port=int(os.getenv("QDRANT_PORT", 6333))
)

if not qdrant.collection_exists(COLLECTION_NAME):
    qdrant.create_collection(
        collection_name=COLLECTION_NAME,
        vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE)
    )
    logger.info(f"新建向量集合：{COLLECTION_NAME}")

def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"last_commit": None}

def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")

def check_is_git_repo(repo_root: str):
    cmd = ["git", "-C", repo_root, "rev-parse", "--is-inside-work-tree"]
    try:
        subprocess.run(cmd, capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError:
        logger.error(f"{repo_root} 不是有效的 git 仓库")
        raise RuntimeError(f"❌ {repo_root} 不是有效的 git 仓库，请检查配置")

def get_current_head(repo_root: str):
    cmd = ["git", "-C", repo_root, "rev-parse", "HEAD"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return result.stdout.strip()
    except subprocess.CalledProcessError as e:
        logger.error("获取 HEAD 失败，确认 git pull 成功、无冲突")
        raise RuntimeError("❌ 获取 HEAD 失败，请先确认 git pull 成功、无冲突、仓库状态正常") from e

def get_diff_files(repo_root: str, from_commit: str, to_commit: str):
    cmd = [
        "git", "-C", repo_root,
        "diff", "--name-only",
        f"{from_commit}...{to_commit}"
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError as e:
        logger.error("获取变更文件失败，检查 git 冲突")
        raise RuntimeError(
            "❌ 获取变更文件失败。请确认：git pull 执行成功，没有合并冲突、未提交的异常合并状态。"
        ) from e
    rel_paths = result.stdout.splitlines()
    full_paths = []
    for p in rel_paths:
        p = p.strip()
        if p:
            full_paths.append(os.path.abspath(os.path.join(repo_root, p)))
    return full_paths

def chunk_text(text: str, chunk_size: int, overlap: int):
    chunks = []
    start = 0
    while start < len(text):
        end = start + chunk_size
        chunks.append(text[start:end])
        start += chunk_size - overlap
    return chunks

def delete_file_all_points(file_path: str):
    qdrant.delete(
        collection_name=COLLECTION_NAME,
        filter={
            "must": [{"key": "file", "match": {"value": file_path}}]
        }
    )

def is_skip_file(file_path: str):
    p = Path(file_path)
    if any(part in SKIP_DIRS for part in p.parts):
        return True
    if p.suffix.lower() in SKIP_EXT:
        return True
    return False

def index_one_file(file_path: str):
    p = Path(file_path)
    if is_skip_file(file_path):
        logger.debug(f"跳过文件：{p}")
        return
    if not p.exists():
        delete_file_all_points(str(p))
        logger.info(f"🗑️ 文件已删除，清理向量：{p}")
        return
    try:
        content = p.read_text(encoding="utf-8")
    except Exception as e:
        logger.warning(f"读取文件失败 {p}, err={e}")
        return

    delete_file_all_points(str(p))
    chunks = chunk_text(content, CHUNK_SIZE, CHUNK_OVERLAP)
    for idx, chunk in enumerate(chunks):
        vec = model.encode(chunk).tolist()
        pid = str(uuid.uuid4())
        qdrant.upsert(collection_name=COLLECTION_NAME, points=[
            PointStruct(id=pid, vector=vec, payload={"file": str(p), "snippet": chunk})
        ])
    logger.info(f"✅ indexed: {p}")

def full_scan():
    for p in Path(CODE_ROOT).rglob("*"):
        if p.is_dir():
            continue
        index_one_file(str(p))
    logger.info("✅ 全量扫描完成")

if __name__ == "__main__":
    logger.info("==== 提示：请你先手动执行 git pull，确认拉取成功、无冲突，再运行本索引脚本 ====")
    try:
        check_is_git_repo(CODE_ROOT)
        state = load_state()
        last_commit = state.get("last_commit")
        now_head = get_current_head(CODE_ROOT)

        if last_commit is None:
            logger.info("首次索引，执行全量扫描")
            full_scan()
        else:
            if last_commit == now_head:
                logger.info("代码没有更新，无需重新索引")
            else:
                logger.info(f"对比 {last_commit} -> {now_head}")
                changed = get_diff_files(CODE_ROOT, last_commit, now_head)
                logger.info(f"本次变更文件数量：{len(changed)}")
                for fpath in changed:
                    index_one_file(fpath)

        state["last_commit"] = now_head
        save_state(state)
        logger.info("✅ 索引状态保存完成")
    except Exception as err:
        logger.error(err)
        exit(1)
""",
    "jira_client.py": """import os
import requests
from dotenv import load_dotenv
from logger_util import logger
from security_check import check_jira_response_status

load_dotenv()

BASE = os.getenv("JIRA_BASE_URL")
EMAIL = os.getenv("JIRA_EMAIL")
TOKEN = os.getenv("JIRA_TOKEN")
ACCEPTANCE_FIELD = os.getenv("JIRA_ACCEPTANCE_FIELD", "")

def adf_to_plain_text(adf):
    if not adf or "content" not in adf:
        return ""
    text = []
    def walk(node):
        if node.get("type") == "text":
            text.append(node.get("text", ""))
        for child in node.get("content", []):
            walk(child)
    walk(adf)
    return " ".join(text)

def get_issue_by_url(url: str):
    if not BASE or not EMAIL or not TOKEN:
        logger.error("Jira 配置缺失，请检查 .env")
        raise RuntimeError("Jira 配置缺失，请检查 .env")
    key = url.rstrip("/").split("/")[-1]
    auth = (EMAIL, TOKEN)
    try:
        resp = requests.get(
            f"{BASE}/rest/api/3/issue/{key}?expand=subtasks",
            auth=auth,
            timeout=20
        )
        check_jira_response_status(resp)
        resp.raise_for_status()
        data = resp.json()
        story = {
            "key": data["key"],
            "summary": data["fields"]["summary"],
            "description": adf_to_plain_text(data["fields"].get("description", {})),
            "acceptance": data["fields"].get(ACCEPTANCE_FIELD, ""),
            "subtasks": []
        }
        for sub in data["fields"].get("subtasks", []):
            story["subtasks"].append({"key": sub["key"], "summary": sub["fields"]["summary"]})
        logger.info(f"成功拉取 Jira 工单：{key}")
        return story
    except Exception as e:
        logger.error(f"拉取 Jira 失败: {e}")
        raise
""",
    "db_schema_client.py": """import os
import pymysql
from dotenv import load_dotenv
from logger_util import logger
from security_check import check_db_readonly_sql

load_dotenv()
DB_READONLY_CHECK = os.getenv("DB_READONLY_CHECK", "true").lower() == "true"

def list_table_schema():
    try:
        conn = pymysql.connect(
            host=os.getenv("DB_HOST"),
            user=os.getenv("DB_USER"),
            password=os.getenv("DB_PASS"),
            database=os.getenv("DB_NAME"),
            connect_timeout=int(os.getenv("DB_TIMEOUT", "10"))
        )
        cur = conn.cursor()
        sql_list_tables = "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = DATABASE()"
        if DB_READONLY_CHECK and not check_db_readonly_sql(sql_list_tables):
            raise PermissionError("禁止执行高危 SQL")
        cur.execute(sql_list_tables)
        tables = [r[0] for r in cur.fetchall()]
        out = {}
        for t in tables:
            sql_desc = f"DESC `{t}`"
            if DB_READONLY_CHECK and not check_db_readonly_sql(sql_desc):
                raise PermissionError("禁止执行高危 SQL")
            cur.execute(sql_desc)
            cols = []
            for row in cur.fetchall():
                cols.append({
                    "field": row[0],
                    "type": row[1],
                    "null": row[2],
                    "key": row[3],
                    "default": row[4],
                    "extra": row[5]
                })
            out[t] = cols
        cur.close()
        conn.close()
        logger.info("成功获取数据库表结构")
        return out
    except Exception as e:
        logger.error(f"读取数据库失败：{e}")
        return {"error": str(e)}
""",
    "code_index.py": """import os
from sentence_transformers import SentenceTransformer
from qdrant_client import QdrantClient
from dotenv import load_dotenv
from logger_util import logger

load_dotenv()
model = SentenceTransformer("all-MiniLM-L6-v2")
qdrant = QdrantClient(host=os.getenv("QDRANT_HOST"), port=int(os.getenv("QDRANT_PORT")))
COLLECTION = "code_snippets"

def search_code(query: str, top_k: int = 8):
    vec = model.encode(query).tolist()
    res = qdrant.search(collection_name=COLLECTION, query_vector=vec, limit=top_k)
    logger.info(f"向量检索完成，命中 {len(res)} 条")
    return [{"file": hit.payload["file"], "snippet": hit.payload["snippet"]} for hit in res]
""",
    "rerank_eval.py": """from sentence_transformers import CrossEncoder
from logger_util import logger

rerank_model = CrossEncoder("cross-encoder/ms-marco-MiniLM-L-6-v2")

def rerank(query: str, candidates: list):
    if not candidates:
        logger.info("重排：候选列表为空")
        return []
    pairs = [(query, item["snippet"]) for item in candidates]
    scores = rerank_model.predict(pairs)
    for i, s in enumerate(scores):
        candidates[i]["score"] = float(s)
    sorted_list = sorted(candidates, key=lambda x: x["score"], reverse=True)
    logger.info(f"重排完成，共 {len(sorted_list)} 条")
    return sorted_list

def calc_recall(ground_truth_files: list, result_files: list):
    if not ground_truth_files:
        return 0.0
    hit = set(ground_truth_files) & set(result_files)
    return len(hit) / len(ground_truth_files)
""",
    "server.py": """from mcp.server.fastmcp import FastMCP
from jira_client import get_issue_by_url
from code_index import search_code
from db_schema_client import list_table_schema
from rerank_eval import rerank
from logger_util import logger

mcp = FastMCP("jira-code-review")

@mcp.tool()
def fetch_jira_story(jira_url: str):
    """输入 Jira story URL，返回 story + subtask 内容（描述转为纯文本）"""
    return get_issue_by_url(jira_url)

@mcp.tool()
def search_related_code(query: str):
    """根据需求文本检索代码，粗召回后重排"""
    raw = search_code(query, top_k=8)
    return rerank(query, raw)

@mcp.tool()
def get_database_schema():
    """获取全部数据表结构（只读）"""
    return list_table_schema()

if __name__ == "__main__":
    logger.info("MCP Server 启动")
    mcp.run()
""",
    "test_all.py": """import os
from dotenv import load_dotenv
from logger_util import logger
from jira_client import get_issue_by_url
from db_schema_client import list_table_schema
from code_index import search_code
from rerank_eval import rerank, calc_recall

load_dotenv()

def test_env():
    logger.info("==== 【1】环境变量校验 ====")
    required = ["CODE_ROOT", "JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_TOKEN",
                "QDRANT_HOST", "DB_HOST", "DB_USER", "DB_PASS", "DB_NAME"]
    ok = True
    for k in required:
        val = os.getenv(k)
        if not val:
            logger.error(f"缺失环境变量：{k}")
            ok = False
        else:
            logger.info(f"{k} 已配置")
    return ok

def test_jira():
    logger.info("==== 【2】Jira 连通测试 ====")
    test_url = "https://xxx.公司内网.com/browse/ISSUE-123"
    try:
        data = get_issue_by_url(test_url)
        logger.info(f"Jira 成功，key={data['key']}, summary={data['summary'][:80]}")
        return True
    except Exception as e:
        logger.error(f"Jira 测试失败：{e}")
        return False

def test_db():
    logger.info("==== 【3】数据库表结构测试 ====")
    result = list_table_schema()
    if "error" in result:
        logger.error(f"数据库失败：{result['error']}")
        return False
    logger.info(f"数据库成功，读取表数量：{len(result)}")
    return True

def test_vector_search_and_rerank():
    logger.info("==== 【4】向量检索 + 重排测试 ====")
    query = "测试查询：创建订单逻辑"
    try:
        raw = search_code(query, top_k=5)
        ranked = rerank(query, raw)
        logger.info(f"粗召回数量：{len(raw)}，重排后数量：{len(ranked)}")
        if ranked:
            logger.info(f"第一条结果文件：{ranked[0]['file']}，分数：{ranked[0].get('score')}")
        return True
    except Exception as e:
        logger.error(f"向量检索/重排失败：{e}")
        return False

def test_recall_metric():
    logger.info("==== 【5】召回率函数单元测试 ====")
    gt = ["a.py", "b.py"]
    pred = ["b.py", "c.py"]
    recall = calc_recall(gt, pred)
    logger.info(f"测试召回率，预期 0.5，计算结果：{recall}")
    return abs(recall - 0.5) < 0.001

def main():
    logger.info("===== 开始全链路自检 =====")
    cases = [
        ("环境变量", test_env),
        ("Jira", test_jira),
        ("数据库", test_db),
        ("向量检索+重排", test_vector_search_and_rerank),
        ("召回率计算", test_recall_metric),
    ]
    pass_count = 0
    for name, fn in cases:
        if fn():
            logger.info(f"✅ {name} 通过")
            pass_count += 1
        else:
            logger.warning(f"❌ {name} 不通过")

    logger.info(f"===== 自检结束：{pass_count}/{len(cases)} 项通过 =====")

if __name__ == "__main__":
    main()
"""
}

for name, content in all_files.items():
    fp = os.path.join(root, name)
    with open(fp, "w", encoding="utf-8") as f:
        f.write(content)

print(f"✅ 全部文件生成完成，目录：{root}")
print("👉 接下来：右键文件夹 → 压缩为 zip，即可拿去部署")
