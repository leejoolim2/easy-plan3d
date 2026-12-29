# Easy Plan3D

A QGIS plugin (4.0 and later) that turns a land use plan and the table of its blocks into a 3D illustration. It aims at the planned number of households of every block, spaces apartments like built estates, puts the buildings on the ground, and compares every lot with its planned values.

**The arrangements are illustrations. They are not a design and not a check against building law.**

![The invented sample plan in 3D](docs/images/sample_plan.png)

Status: 0.2.1, test version, English and Korean. Tested only on one Windows 11 computer (16 GB memory, integrated graphics) with QGIS 4.0.3 and 4.4.0; not tested on macOS or Linux. It uses numpy and shapely 2, which came with both. The apartment pattern was measured on data © OpenStreetMap contributors.

- Input: lots with a block name and a land use, for example from Easy CAD2Lots; a CSV with the limits; a DEM, contours or level ground.
- Output: a 3D view, a table with every limit and where it came from, GeoPackages, and a 4K picture.
- Hand-off: the buildings of single lots can be changed in Easy Massing and are taken back.

## Install
1. Download `easy_plan3d-<version>.zip` from [Releases](https://github.com/leejoolim2/easy-plan3d/releases). Do not unzip it.
2. In QGIS: **Plugins > Manage and Install Plugins > Install from ZIP**.
3. Open it from **Plugins > Easy Plan3D**. The Help button explains each step.

[Easy Massing](https://github.com/leejoolim2/easy-massing) is needed only to change the buildings of single lots by hand. Use version 1.0.0 or later.

## What it does with the table
- Households: apartment lots aim at the number in the table. Whole floors are built, so a few can be missing. The result table shows the number reached and says when it is below the plan. Buildings that you draw yourself are not counted.
- Apartments: slabs or angled buildings by the number of floors, with a distance of 1.0 times the height where it fits. When it does not, the distance goes down to 0.5 times and the table says so. The rules come from statistics of 790 Korean estates, so they may not suit other countries.
- Schools: classrooms in the north, a sports field in the south.
- Not checked: sunlight hours, distances to neighbouring lots, building lines, parking. The ground is not cut on slopes.

## Similar tools
Compared by their descriptions and manuals in December 2026, not by running them.
- **Urban Procedural 3D Studio** (PlanX) also fills many lots automatically within coverage and floor area limits, in a browser view where buildings can be adjusted, and has scenarios and exports that Easy Plan3D does not have.
- **QCity** (North Road) counts dwellings, commercial area and parking for sites and floors that you draw.
- Easy Plan3D is for the case where a table of planned households per block already exists and an illustration on real ground is wanted inside QGIS.

## Try it
Use `examples/sample_plan.gpkg` (layers `lots` and `spot_heights`) and `examples/sample_rules.csv`. Both are invented.

Tests: `python tests/test_fill.py` (numpy and shapely 2). `engine.py` and `masses.py` are copies from Easy Massing and are changed together with it.

## AI assistance
Written with Claude (Anthropic), an AI coding assistant, under the direction of Joolim Lee, who defined the requirements.

License: GPL-2.0-or-later
