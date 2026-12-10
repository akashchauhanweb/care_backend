# CARE backend — AWS Lambda container image (used at deploy time, not for local dev).
FROM public.ecr.aws/lambda/python:3.12

# Install dependencies into the Lambda task root.
COPY requirements.txt ${LAMBDA_TASK_ROOT}/
RUN pip install --no-cache-dir -r ${LAMBDA_TASK_ROOT}/requirements.txt

# Copy application code (entry point + services/ + utilities/ + config).
COPY . ${LAMBDA_TASK_ROOT}/

# Lambda calls `handler` defined in main.py.
CMD ["main.handler"]
