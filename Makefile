PYTHON ?= python3

.PHONY: test
test:
	$(PYTHON) -m unittest discover -s tests -v

.PHONY: check
check: test
	$(PYTHON) -m py_compile pg_walviz/*.py

