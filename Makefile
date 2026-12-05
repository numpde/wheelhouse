override REPOSITORY_ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
override .DEFAULT_GOAL := help

include $(REPOSITORY_ROOT)/make/bootstrap/acquisition/tools/provider.mk

.PHONY: help package proof tests/repo-checks tests/unit tests/integration publish/release
help: ## List the shared package/build lanes and Tool-specific qualification lanes.
	@awk -F ':.*## ' '/^[a-z][a-z0-9_./-]*:.*## / { printf "  make %-28s %s\n", $$1, $$2 }' "$(provider_tools)/provider.mk" "$(REPOSITORY_ROOT)/Makefile"

package: ## Construct the standalone Tool from captured source in the qualified tool image.
proof: ## Qualify bundle, unit behavior and online-acquire/offline-install topology.
tests/repo-checks: ## Check the standalone bundle and immutable release-note convention.
tests/unit: ## Package captured source and run its offline artifact tests.
tests/integration: ## Package captured source, acquire online, then prove offline installation.
publish/release: ## Qualify and publish the newest immutable Tool release.
package proof tests/repo-checks tests/unit tests/integration publish/release:
	@$(provider_inputs); route=none; \
	case '$@' in proof|tests/integration|publish/release) route=$$(choose_network_interface "$$NETWORK_INTERFACE_INPUT" "$$NETWORK_INTERFACE_INPUT_ORIGIN");; esac; \
	exec bash "$(REPOSITORY_ROOT)/tools/maintain.sh" "$(REPOSITORY_ROOT)" "$$NMR_SELECTED_DOCKER_ENDPOINT" '$@' "$$route"
