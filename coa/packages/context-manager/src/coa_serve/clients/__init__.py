# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Upstream service clients for the Context Manager.

All clients are accessed through abstract protocols defined in `base.py`.
The resolution pipeline depends only on these protocols — never on concrete
implementations. This allows a backend swap without changing the
resolution logic.

Unit tests should mock the protocols directly via unittest.mock.AsyncMock.
"""
