"""No test may contact an exchange, including a missed transport double.

Patched at conftest import time (module top level), so the ban already covers pytest
collection and test-module import — not only test bodies.
"""
import socket


def _blocked(*args, **kwargs):
    raise RuntimeError('TEST NETWORK ACCESS FORBIDDEN')


socket.socket.connect = _blocked
socket.socket.connect_ex = _blocked
socket.create_connection = _blocked
