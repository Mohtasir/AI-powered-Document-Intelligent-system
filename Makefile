.PHONY: setup ui run test eval stress report dataset
PY ?= python3

setup:            ## install backend deps (system: tesseract-ocr, poppler not needed)
	$(PY) -m pip install -r backend/requirements-dev.txt
ui:               ## build the React bundle into frontend/dist
	cd frontend && npm install && ./build.sh
run:              ## API + UI on http://localhost:8000
	cd backend && $(PY) -m app.api.app
test:             ## 120+ automated tests (~50 s)
	cd backend && $(PY) -m pytest tests -q
dataset:          ## write the labeled synthetic dataset to ./sample_data/dataset
	cd backend && $(PY) eval/synth.py ../sample_data/dataset
eval:             ## measured evaluation (two seeds) -> backend/eval/results/*.json
	cd backend && $(PY) eval/evaluate.py --seed 7 --out eval/results/run_seed7.json && $(PY) eval/evaluate.py --seed 1234 --out eval/results/run_seed1234.json
stress:           ## 1000-page benchmark
	cd backend && $(PY) eval/evaluate.py --stress 1000 --scan-pages 40 --out eval/results/stress.json
report:           ## regenerate docs/EVALUATION.md from the result files
	cd backend && $(PY) eval/make_report.py
