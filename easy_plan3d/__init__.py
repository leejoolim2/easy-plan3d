# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Joolim Lee
def classFactory(iface):
    from .plugin import EasyPlan3D
    return EasyPlan3D(iface)
