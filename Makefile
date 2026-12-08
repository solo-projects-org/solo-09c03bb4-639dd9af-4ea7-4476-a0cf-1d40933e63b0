.PHONY: help venv install test run seed reproduce verify concurrent-check docker-build docker-up docker-down docker-logs

PYTHON ?= python3
UV ?= uv

help:
	@echo "make venv        创建 .venv 并安装依赖（需要 uv）"
	@echo "make test        运行 pytest（29 项）"
	@echo "make run         本地启动 uvicorn（127.0.0.1:8000，开启演示接口）"
	@echo "make seed        直接向 ./data/accounting.db 载入示范数据"
	@echo "make reproduce    对已启动的服务运行补报前后 API 走查并断言"
	@echo "make concurrent-check 按场汇总并发一致性试跑（退回改报/增删活动）"
	@echo "make verify      仅校验 docs/reproduce-output 中的响应证据"
	@echo "make docker-up  docker compose 构建并后台启动"
	@echo "make docker-down 停止并移除容器（保留数据卷）"

venv:
	$(UV) venv .venv --python $(PYTHON)
	$(UV) pip install --python .venv/bin/python -r requirements.txt

install: venv

test:
	.venv/bin/python -m pytest tests/ -q

run:
	DB_PATH=./data/accounting.db ENABLE_DEMO_ENDPOINTS=1 .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000

seed:
	DB_PATH=./data/accounting.db .venv/bin/python scripts/seed_demo.py

reproduce:
	BASE_URL=$${BASE_URL:-http://127.0.0.1:8000} bash scripts/reproduce.sh

verify:
	.venv/bin/python scripts/verify_reproduce.py docs/reproduce-output

concurrent-check:
	.venv/bin/python scripts/concurrent_summary_check.py $${BASE_URL:+--base-url $$BASE_URL}

docker-build:
	docker compose build

docker-up:
	docker compose up -d --build
	docker compose ps

docker-logs:
	docker compose logs -f api

docker-down:
	docker compose down
