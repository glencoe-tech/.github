FROM python:3.12-slim-bookworm
RUN python -c "print(1)" | tee /tmp/out
USER 10001
CMD ["python", "-m", "app"]
