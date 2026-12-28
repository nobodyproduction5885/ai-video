# Video Studio Development Makefile

.PHONY: help install dev test lint format clean build docker-build docker-run setup

# Default target
help: ## Show this help message
	@echo "Video Studio Development Commands:"
	@echo ""
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-15s\033[0m %s\n", $$1, $$2}'

install: ## Install dependencies
	pip install --upgrade pip
	pip install -r requirements-dev.txt
	pip install -e .

setup: ## Full development setup
	python -m venv venv
	@echo "Activate virtual environment with: source venv/bin/activate (Linux/Mac) or venv\\Scripts\\activate (Windows)"
	@echo "Then run: make install"

dev: ## Start development server
	uvicorn app.studio.web:app --reload --host 127.0.0.1 --port 8000

test: ## Run tests
	pytest -v --cov=app --cov-report=html --cov-report=term

test-watch: ## Run tests in watch mode
	pytest-watch --runner "pytest -v"

lint: ## Run linting
	ruff check .
	mypy . --ignore-missing-imports

format: ## Format code
	ruff format .
	ruff check --fix .

format-check: ## Check if code is formatted correctly
	ruff format --check .
	ruff check .

pre-commit: ## Run pre-commit hooks
	pre-commit run --all-files

pre-commit-install: ## Install pre-commit hooks
	pre-commit install

clean: ## Clean up temporary files
	find . -type f -name "*.pyc" -delete
	find . -type d -name "__pycache__" -delete
	find . -type d -name "*.egg-info" -exec rm -rf {} +
	rm -rf build/ dist/ .coverage htmlcov/ .pytest_cache/ .ruff_cache/

build: ## Build package
	python -m build

docker-build: ## Build Docker image
	docker build -t video-studio:latest .

docker-run: ## Run Docker container
	docker-compose up --build

docker-dev: ## Run Docker in development mode
	docker-compose -f docker-compose.yml -f docker-compose.dev.yml up --build

docs: ## Generate documentation
	mkdocs build

docs-serve: ## Serve documentation locally
	mkdocs serve

update-deps: ## Update dependencies
	pip-compile requirements.in
	pip-compile requirements-dev.in

security-check: ## Run security checks
	bandit -r app/
	safety check

profile: ## Run performance profiling
	python -m cProfile -o profile.stats -m app.studio.cli --help
	python -c "import pstats; pstats.Stats('profile.stats').sort_stats('cumulative').print_stats(20)"

install-git-lfs: ## Install and configure Git LFS
	git lfs install
	git lfs track "*.mp4" "*.avi" "*.mov" "*.mkv" "*.webm"
	git add .gitattributes

# Environment setup
env-example: ## Copy environment example
	cp .env.example .env
	@echo "Please edit .env with your actual configuration values"
