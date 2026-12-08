SHELL := /bin/bash
COMPOSE := docker compose -f docker/compose.yaml
DB := agv
MODULES := odoo_agv

.PHONY: help up down restart logs shell psql upgrade test smoke reset

help:
	@echo "up        起 Odoo + PostgreSQL，首次会建库装模块"
	@echo "down      停止"
	@echo "restart   重启 Odoo（改完 JS/SCSS 用）"
	@echo "upgrade   升级模块（改完 XML/模型用），然后重启"
	@echo "test      跑插件测试（事务内，回滚，不发外部请求）"
	@echo "shell     Odoo shell"
	@echo "psql      连数据库"
	@echo "smoke     用 Playwright 点一遍首屏（需要 @playwright/test）"
	@echo "reset     清空所有数据（删卷）"

## 起环境：建库 -> 装模块 -> 起 Odoo -> 等健康
up:
	$(COMPOSE) up -d db
	@printf "等待数据库"
	@until $(COMPOSE) exec -T db pg_isready -U odoo -d $(DB) >/dev/null 2>&1; do printf "."; sleep 1; done
	@echo " ok"
	$(COMPOSE) run --rm odoo -d $(DB) -i $(MODULES) --stop-after-init --without-demo=all
	$(COMPOSE) up -d odoo
	@printf "等待 Odoo 就绪"
	@for i in $$(seq 1 60); do \
	  s=$$(docker inspect -f '{{.State.Health.Status}}' $$($(COMPOSE) ps -q odoo) 2>/dev/null || echo starting); \
	  if [ "$$s" = "healthy" ]; then printf " ok\n"; break; fi; \
	  printf "."; sleep 2; \
	done

down:
	$(COMPOSE) down

restart:
	$(COMPOSE) restart odoo

## 改了 XML/模型之后：升级 + 重启（只升级不重启，注册表还是旧的）
upgrade:
	$(COMPOSE) run --rm odoo -d $(DB) -u $(MODULES) --stop-after-init
	$(COMPOSE) restart odoo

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

reset:
	$(COMPOSE) down -v
	@echo "已重置"
