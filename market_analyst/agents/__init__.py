"""V3 rule-based, offline, paper-only multi-agent review.

This package is deliberately independent of the live Telegram/order pipeline.
No broker orders, OpenAI calls or Telegram signals are issued here.
"""
from .supervisor import review_candidate
__all__ = ["review_candidate"]
