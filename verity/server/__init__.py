"""Verity as a background service: a job queue with one worker per drive, a web API, and
disc watching that queues rips by itself.  `verity serve` runs it; `verity queue` and the
web page at http://localhost:8642/ talk to it."""
