SHELL := /bin/bash
COMPOSE := docker compose --project-name odoo-agv -f docker/compose.yaml
DB := agv
MODULES := odoo_agv

.PHONY: help up down restart logs shell psql upgrade test smoke reset test-deploy test-dispatch

help:
	@echo "up        起 Odoo + PostgreSQL，首次会建库装模块"
	@echo "down      停止"
	@echo "restart   重启 Odoo（改完 JS/SCSS 用）"
	@echo "upgrade   升级模块（改完 XML/模型用），然后重启"
	@echo "test      跑插件测试（事务内，回滚，不发外部请求）"
	@echo "shell     Odoo shell"
	@echo "psql      连数据库"
	@echo "smoke     用 Playwright 点一遍首屏（需要 @playwright/test）"
	@echo "test-dispatch  离线检查派车、撤单和过账回执"
	@echo "test-deploy  离线检查部署配置和重置保护"
	@echo "reset     删除专用开发环境数据卷（含其他数据库时拒绝）"

## 起环境：建库 -> 装模块 -> 起 Odoo -> 等健康
up:
	$(COMPOSE) up -d --wait --wait-timeout 180 db
	$(COMPOSE) run --no-deps --rm odoo -d $(DB) -i $(MODULES) --stop-after-init --without-demo=all
	$(COMPOSE) up -d --wait --wait-timeout 180 odoo

down:
	$(COMPOSE) down

restart:
	$(COMPOSE) restart odoo

## 改了 XML/模型之后：升级 + 重启（只升级不重启，注册表还是旧的）
upgrade:
	$(COMPOSE) up -d --wait --wait-timeout 180 db
	$(COMPOSE) stop odoo
	$(COMPOSE) run --rm --no-deps odoo -d $(DB) -u $(MODULES) --stop-after-init
	$(COMPOSE) up -d --no-deps --wait --wait-timeout 180 odoo

logs:
	$(COMPOSE) logs -f odoo

shell:
	$(COMPOSE) run --rm -T odoo odoo shell -d $(DB) --stop-after-init

psql:
	$(COMPOSE) exec db psql -U odoo -d $(DB)

test:
	$(COMPOSE) run --rm odoo -d $(DB) --test-enable \
	  --test-tags=/odoo_agv --stop-after-init

smoke:
	node scripts/ui-smoke.cjs

test-deploy:
	python3 scripts/test_deploy.py

reset:
	@other=$$($(COMPOSE) exec -T db psql -XAt -U odoo -d postgres -v ON_ERROR_STOP=1 -c \
		"SELECT count(*) FROM pg_database WHERE NOT datistemplate AND datname NOT IN ('postgres','agv')") && \
		[[ "$$other" == 0 ]] || { echo "无法确认是专用开发数据库，已拒绝删除卷。"; exit 1; }
	$(COMPOSE) down -v
	@echo "已重置"

test-dispatch:
	python3 -I -S -B scripts/test_dispatch.py
