# Advanced Material Override

Show one material on everything in a Blender file, except what you exclude. Made for clay renders and lighting checks on real production scenes.

Requires Blender 4.2 or newer.

## How it works

The add-on never changes which material is assigned to what. It adds a few tagged nodes inside each material that bypass the original shader, and removes them again on cancel. Everything that uses the material follows:

- material slots linked to the data or to the object
- collection instances at any depth, and linked libraries
- Geometry Nodes, including material inputs and Material Selection
- curves, text, metaballs, hair curves and point clouds
- surfaces that have no material at all

## Usage

The panel is in `Properties > Material` and, for when a camera or light is active, `Properties > View Layer`.

1. Pick an **Override** material, or leave it empty for a neutral clay.
2. Click **Apply Override**. Click **Cancel Override** to go back.

Everything can be changed while the override is on, including the override shader itself.

**Keep**

| Option | Effect |
| --- | --- |
| Glass | Glass and other see-through materials stay, so light still gets in |
| Lights | Emissive materials stay, so they keep lighting the scene |
| Cutouts | Opacity maps still apply, so leaves and fences keep their shape |
| Bump & Displacement | Each material's own normal, bump and displacement shows under the override |

**Exclude**: pick a material to add it to the list, or use **From Selection** to add every material on the selected objects.

Volume-only, holdout and Grease Pencil materials are always left alone.

## Saving

Files are always saved with the original materials. If the override was on, it is applied again when the file opens with the add-on enabled.

## Utilities

- **Purge Empty Material Slots** removes empty slots, but keeps those that faces are assigned to.
- **Purge Duplicate Geometry** deletes meshes that sit exactly on an identical one with the same materials and modifiers.

## Files from version 1

Exclude lists carry over. If a file was saved with a version 1 override still on, a **Restore Version 1 Override** button appears in the panel.

## Known limits

- The override affects the whole file, so all scenes in it.
- Extra Geometry Nodes instances that have no material keep Blender's default white.
- Materials are excluded as a whole, not per object.

## Installation

`Edit > Preferences > Get Extensions > Install from Disk`, then pick the zip.
