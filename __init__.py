# SPDX-License-Identifier: GPL-3.0-or-later
# Advanced Material Override
# Author: Nana Beniako
#
# How it works
# ------------
# Material *assignments* are never touched. Each material that should be
# overridden gets a few extra nodes: a group holding the override shader, and a
# Material Output that takes over from the original one. Everything that points
# at the material (slots, Geometry Nodes, instances, linked libraries) follows
# without being visited, and cancelling only means deleting the tagged nodes.
#
# `sync()` is the single entry point: it compares what every material should
# look like with what it does look like, and fixes the difference. It is safe
# to call at any time, which is what makes undo, save, load and live edits work.

bl_info = {
    "name": "Advanced Material Override",
    "blender": (4, 2, 0),
    "category": "Material",
    "version": (2, 0, 1),
    "author": "Nana Beniako",
    "description": "Non-destructive material override with an exclude list",
    "location": "Properties > Material / View Layer",
    "support": "COMMUNITY",
}

import json

import bpy
import numpy as np
from bpy.app.handlers import persistent
from mathutils import Vector
from mathutils.kdtree import KDTree

TAG = "amo"                    # on every node / datablock the add-on creates
WAS_ACTIVE = "amo_was_active"  # on the user's Material Output that was active
WAS_TARGET = "amo_was_target"  # on the user's engine-specific Material Outputs
SETTINGS = "amo_settings"      # on materials: render settings before override
NO_NODES = "amo_no_nodes"      # on materials: "Use Nodes" was off
WAS_DATA_LINK = "amo_was_data_link"  # on objects: first slot was linked to the data
ADDED_SLOT = "amo_added_slot"  # on object data: slot added for the fill material

# Material settings that belong to the shader and so follow the override.
SURFACE_SETTINGS = (
    "surface_render_method", "use_backface_culling",
    "use_backface_culling_shadow", "use_transparent_shadow",
    "use_raytrace_refraction", "thickness_mode",
)

TEXTURED = {
    'ATTRIBUTE', 'VERTEX_COLOR', 'UVMAP', 'TEX_COORD', 'OBJECT_INFO',
    'HAIR_INFO', 'PARTICLE_INFO', 'NEW_GEOMETRY', 'SCRIPT',
}


# -----------------------------------------------------------------------------
# Reading shader trees
# -----------------------------------------------------------------------------

def source(sock):
    """Output socket feeding `sock`, looking through reroutes and muted nodes."""
    for _ in range(1000):
        link = next((l for l in sock.links if not l.is_muted), None) if sock.is_linked else None
        if link is None:
            return None
        out, node = link.from_socket, link.from_node
        if node.type == 'REROUTE':
            sock = node.inputs[0]
        elif node.mute:
            sock = next((l.from_socket for l in node.internal_links
                         if l.to_socket == out), None)
            if sock is None:
                return None
        else:
            return out
    return None


def group_result(tree, identifier):
    """Input socket of the active Group Output that matches `identifier`."""
    outs = [n for n in tree.nodes if n.type == 'GROUP_OUTPUT']
    node = next((n for n in outs if n.is_active_output), outs[0] if outs else None)
    return next((s for s in node.inputs if s.identifier == identifier), None) if node else None


def constant(sock, stack=(), depth=0):
    """Value of an input if it is constant, else None. `stack`: enclosing group nodes."""
    out = source(sock)
    if out is not None:
        return output_value(out, stack, depth + 1) if depth < 64 else None
    value = getattr(sock, "default_value", None)
    return tuple(value)[:3] if hasattr(value, "__len__") and not isinstance(value, str) else value


def output_value(out, stack, depth):
    """Work out what a node outputs, for the nodes that asset add-ons put between
    a fixed value and the shader. Returns None when it varies or is unknown."""
    node = out.node

    def value(sock):
        return constant(sock, stack, depth)

    def vector(sock):
        v = value(sock)
        return None if v is None or isinstance(v, str) else v if isinstance(v, tuple) else (v,) * 3

    def is_black(v):
        return v is not None and max(map(abs, v)) < 1e-6

    black = (0.0, 0.0, 0.0)
    if node.type in {'VALUE', 'RGB'}:
        v = node.outputs[0].default_value
        return tuple(v)[:3] if hasattr(v, "__len__") else v
    if node.type == 'GROUP_INPUT':
        outer = next((s for s in stack[-1].inputs if s.identifier == out.identifier), None) if stack else None
        return constant(outer, stack[:-1], depth) if outer is not None else None
    if node.type == 'GROUP':
        inner = group_result(node.node_tree, out.identifier) if node.node_tree else None
        return constant(inner, (*stack, node), depth) if inner is not None else None
    if node.type == 'TEX_IMAGE':
        return black if node.image is None and out.identifier == 'Color' else None

    if node.type == 'MATH':
        a, b = as_float(value(node.inputs[0])), as_float(value(node.inputs[1]))
        if node.operation == 'MULTIPLY' and 0.0 in (a, b):
            return 0.0
        if a is None or b is None:
            return None
        result = {'ADD': a + b, 'SUBTRACT': a - b, 'MULTIPLY': a * b,
                  'MINIMUM': min(a, b), 'MAXIMUM': max(a, b)}.get(node.operation)
        return min(max(result, 0.0), 1.0) if result is not None and node.use_clamp else result

    if node.type in {'MIX', 'MIX_RGB'}:
        inputs = [s for s in node.inputs if s.enabled]
        if len(inputs) != 3 or getattr(node, "factor_mode", 'UNIFORM') != 'UNIFORM':
            return None
        fac = as_float(value(inputs[0]))
        a, b = vector(inputs[1]), vector(inputs[2])
        blend = node.blend_type if getattr(node, "data_type", 'RGBA') == 'RGBA' else 'MIX'
        if fac == 0.0:
            return a
        if blend == 'MULTIPLY' and (is_black(a) or (fac == 1.0 and is_black(b))):
            return black
        if blend == 'MIX' and fac == 1.0:
            return b
        if is_black(a) and is_black(b) and blend in {
                'MIX', 'ADD', 'MULTIPLY', 'SCREEN', 'OVERLAY', 'SUBTRACT', 'DARKEN',
                'LIGHTEN', 'HUE', 'SATURATION', 'COLOR', 'VALUE'}:
            return black
        if None in (fac, a, b):
            return None
        if blend == 'MIX':
            return tuple(x + (y - x) * fac for x, y in zip(a, b))
        if blend == 'MULTIPLY':
            return tuple(x * (1 - fac + fac * y) for x, y in zip(a, b))
        if blend == 'ADD':
            return tuple(x + fac * y for x, y in zip(a, b))
        return None

    if node.type == 'BRIGHTCONTRAST':
        color = vector(node.inputs['Color'])
        bright, contrast = (as_float(value(node.inputs[i])) for i in (1, 2))
        if None in (color, bright, contrast):
            return None
        return tuple(max((1 + contrast) * c + bright - contrast * 0.5, 0.0) for c in color)
    if node.type == 'HUE_SAT':
        gain, fac = as_float(value(node.inputs['Value'])), as_float(value(node.inputs[3]))
        return black if is_black(vector(node.inputs['Color'])) or (gain, fac) == (0.0, 1.0) else None
    if node.type in {'GAMMA', 'RGBTOBW', 'SEPARATE_COLOR', 'SEPRGB'}:
        return black if is_black(vector(node.inputs[0])) else None
    if node.type == 'CLAMP':
        v, low, high = (as_float(value(s)) for s in node.inputs)
        return min(max(v, low), high) if None not in (v, low, high) else None
    return None


def as_float(value):
    if value is None or isinstance(value, str):
        return None
    if isinstance(value, tuple):
        return sum(value[:3]) / 3
    return float(value)


def find_input(node, *names):
    return next((s for s in node.inputs if s.enabled and s.name.lower() in names), None)


def alpha_input(node):
    if node.type in {'BSDF_TRANSPARENT', 'MIX_SHADER', 'ADD_SHADER', 'GROUP'}:
        return None
    return find_input(node, "alpha", "opacity", "geometry opacity")


def upstream_types(sock):
    """Types of all nodes that influence `sock`, including inside groups."""
    types, seen, todo = set(), set(), [(sock, ())]
    while todo:
        sock, stack = todo.pop()
        out = source(sock)
        if out is None:
            continue
        node = out.node
        types.add(node.type)
        if node.type == 'GROUP':  # only the group inputs this output really uses
            inner = group_result(node.node_tree, out.identifier) if node.node_tree else None
            if inner is not None and len(stack) < 64:
                todo.append((inner, (*stack, node)))
        elif node.type == 'GROUP_INPUT':
            outer = next((s for s in stack[-1].inputs if s.identifier == out.identifier), None) if stack else None
            if outer is not None:
                todo.append((outer, stack[:-1]))
        else:
            key = (node.as_pointer(), *(n.as_pointer() for n in stack))
            if key not in seen:
                seen.add(key)
                todo.extend((s, stack) for s in node.inputs)
    return types


def is_textured(types):
    return any(t.startswith('TEX_') or t in TEXTURED for t in types)


def shader_traits(sock, stack=(), depth=0):
    """What a surface does: {'GLASS', 'LIGHT', 'HOLDOUT'} subset."""
    out = source(sock)
    if out is None or depth > 64:
        return set()
    node = out.node

    if node.type == 'GROUP':
        inner = group_result(node.node_tree, out.identifier) if node.node_tree else None
        return shader_traits(inner, (*stack, node), depth + 1) if inner is not None else set()
    if node.type == 'GROUP_INPUT':
        outer = next((s for s in stack[-1].inputs if s.identifier == out.identifier), None) if stack else None
        return shader_traits(outer, stack[:-1], depth + 1) if outer is not None else set()
    if node.type == 'ADD_SHADER':
        return (shader_traits(node.inputs[0], stack, depth + 1)
                | shader_traits(node.inputs[1], stack, depth + 1))
    if node.type == 'MIX_SHADER':
        fac = as_float(constant(node.inputs[0], stack))
        sides = [node.inputs[1], node.inputs[2]]
        if fac is not None and fac <= 0.0:
            return shader_traits(sides[0], stack, depth + 1)
        if fac is not None and fac >= 1.0:
            return shader_traits(sides[1], stack, depth + 1)
        traits = set()
        for side in sides:
            traits |= shader_traits(side, stack, depth + 1)
        # See-through by a fixed or angle-dependent amount is architectural
        # glass; by a texture it is a cutout; by Light Path only a render trick.
        shaders = [s.node.type for s in map(source, sides) if s is not None]
        if 'BSDF_TRANSPARENT' in shaders:
            types = upstream_types(node.inputs[0])
            if fac is not None or (not is_textured(types) and types & {'FRESNEL', 'LAYER_WEIGHT'}):
                traits.add('GLASS')
        return traits

    if node.type in {'BSDF_GLASS', 'BSDF_REFRACTION'}:
        return {'GLASS'}
    if node.type == 'HOLDOUT':
        return {'HOLDOUT'}
    if node.type == 'EMISSION':
        strength = as_float(constant(node.inputs['Strength'], stack))
        color = as_float(constant(node.inputs['Color'], stack))
        return set() if strength == 0.0 or color == 0.0 else {'LIGHT'}

    traits = set()
    transmission = find_input(node, "transmission", "transmission weight")
    if transmission is not None and (as_float(constant(transmission, stack)) or 0.0) >= 0.5:
        traits.add('GLASS')
    alpha = alpha_input(node)
    if alpha is not None:
        value = as_float(constant(alpha, stack))
        if value is not None and value < 0.999:
            traits.add('GLASS')
    strength = find_input(node, "emission strength", "emission luminance", "emission weight")
    color = find_input(node, "emission", "emission color")
    if strength is not None or color is not None:
        s = as_float(constant(strength, stack)) if strength is not None else 1.0
        c = as_float(constant(color, stack)) if color is not None else 1.0
        if s != 0.0 and c != 0.0:
            traits.add('LIGHT')
    return traits


# -----------------------------------------------------------------------------
# Building nodes
# -----------------------------------------------------------------------------

class Extractor:
    """Pulls the cutout mask or the normal out of an existing shader.

    Results are a socket in the given tree or a constant. Shader groups are
    never edited: when the wanted value lives inside one, a temporary copy of
    the group with an extra output is used instead.
    """

    def __init__(self):
        self.groups = {}

    @staticmethod
    def add(tree, idname):
        node = tree.nodes.new(idname)
        node[TAG] = True
        node.hide = True
        node.select = False
        return node

    def math(self, tree, operation, a, b):
        if not hasattr(a, "node") and not hasattr(b, "node"):
            return {'SUBTRACT': a - b, 'ADD': a + b}[operation]
        node = self.add(tree, "ShaderNodeMath")
        node.operation = operation
        node.use_clamp = True
        for sock, value in zip(node.inputs, (a, b)):
            self.feed(tree, value, sock)
        return node.outputs[0]

    @staticmethod
    def feed(tree, value, sock):
        if hasattr(value, "node"):
            tree.links.new(value, sock)
        else:
            sock.default_value = value

    def value_of(self, sock):
        value = as_float(constant(sock))
        return value if value is not None else source(sock)

    def lerp(self, tree, a, b, fac):
        if not hasattr(fac, "node"):
            if fac <= 0.0:
                return a
            if fac >= 1.0:
                return b
        if not hasattr(a, "node") and not hasattr(b, "node"):
            if a == b:
                return a
            if (a, b) == (0.0, 1.0):
                return fac
            if (a, b) == (1.0, 0.0):
                return self.math(tree, 'SUBTRACT', 1.0, fac)
        node = self.add(tree, "ShaderNodeMix")  # float mode: Factor, _, A, B
        for index, value in ((0, fac), (2, a), (3, b)):
            self.feed(tree, value, node.inputs[index])
        return node.outputs[0]

    def alpha(self, tree, sock, depth=0):
        """Opacity of the shader feeding `sock`."""
        out = source(sock)
        if out is None or depth > 64:
            return 1.0
        node = out.node
        if node.type == 'BSDF_TRANSPARENT':
            return self.math(tree, 'SUBTRACT', 1.0, self.value_of(node.inputs['Color']))
        if node.type == 'MIX_SHADER':
            a = self.alpha(tree, node.inputs[1], depth + 1)
            b = self.alpha(tree, node.inputs[2], depth + 1)
            if 'LIGHT_PATH' in upstream_types(node.inputs[0]):
                return b if a == 0.0 else a
            return self.lerp(tree, a, b, self.value_of(node.inputs[0]))
        if node.type == 'ADD_SHADER':
            a = self.alpha(tree, node.inputs[0], depth + 1)
            b = self.alpha(tree, node.inputs[1], depth + 1)
            if a == 1.0 or b == 1.0:
                return b if a == 1.0 else a
            return self.math(tree, 'SUBTRACT', self.math(tree, 'ADD', a, b), 1.0)
        if node.type == 'GROUP':
            return self.through_group(tree, node, out, 'alpha', depth)
        opacity = alpha_input(node)
        return self.value_of(opacity) if opacity is not None else 1.0

    def normal(self, tree, sock, depth=0):
        """First bump / normal map used by the shader feeding `sock`, or None."""
        out = source(sock)
        if out is None or depth > 64:
            return None
        node = out.node
        if node.type in {'MIX_SHADER', 'ADD_SHADER'}:
            for side in node.inputs:
                if side.type == 'SHADER':
                    found = self.normal(tree, side, depth + 1)
                    if found is not None:
                        return found
            return None
        if node.type == 'GROUP':
            return self.through_group(tree, node, out, 'normal', depth)
        normal = find_input(node, "normal", "geometry normal")
        return source(normal) if normal is not None else None

    def through_group(self, tree, node, out, kind, depth):
        nothing = 1.0 if kind == 'alpha' else None
        if node.node_tree is None:
            return nothing
        key = (node.node_tree.as_pointer(), kind, out.identifier)
        if key not in self.groups:
            self.groups[key] = self.open_group(node.node_tree, out.identifier, kind, depth)
        how, payload = self.groups[key]
        if how == 'CONSTANT':
            return payload
        if how == 'INPUT':  # simply passed in from outside
            outer = next((s for s in node.inputs if s.identifier == payload), None)
            if outer is None:
                return nothing
            return self.value_of(outer) if kind == 'alpha' else source(outer)
        inst = self.add(tree, "ShaderNodeGroup")
        inst.node_tree = payload
        for src, dst in zip(node.inputs, inst.inputs):
            feeding = source(src)
            if feeding is not None:
                tree.links.new(feeding, dst)
            elif hasattr(src, "default_value"):
                try:
                    dst.default_value = src.default_value
                except (TypeError, AttributeError):
                    pass
        return inst.outputs[-1]

    def open_group(self, group, identifier, kind, depth):
        copy = group.copy()
        copy.name = ".AMO " + group.name
        copy.use_fake_user = False
        copy[TAG] = True
        if copy.asset_data:
            copy.asset_clear()
        inner = group_result(copy, identifier)
        nothing = 1.0 if kind == 'alpha' else None
        result = getattr(self, kind)(copy, inner, depth + 1) if inner is not None else nothing
        if not hasattr(result, "node"):
            bpy.data.node_groups.remove(copy)
            return 'CONSTANT', result
        if result.node.type == 'GROUP_INPUT':
            passed = result.identifier
            bpy.data.node_groups.remove(copy)
            return 'INPUT', passed
        output = inner.node
        copy.interface.new_socket(
            "AMO", in_out='OUTPUT',
            socket_type='NodeSocketFloat' if kind == 'alpha' else 'NodeSocketVector')
        copy.links.new(result, [s for s in output.inputs if s.type != 'CUSTOM'][-1])
        return 'GROUP', copy


SKIP_PROPS = {
    "name", "label", "location", "location_absolute", "width", "height", "select",
    "parent", "color", "use_custom_color", "color_tag", "hide", "show_options",
    "show_preview", "show_texture", "is_active_output",
}


def copy_struct(src, dst):
    """Copy the settings of a node or of a struct inside a node."""
    for prop in src.bl_rna.properties:
        pid = prop.identifier
        if pid in SKIP_PROPS or pid.startswith("bl_") or pid == "rna_type":
            continue
        try:
            value = getattr(src, pid)
            if prop.type == 'COLLECTION':
                if pid.endswith("_items"):  # repeat zones, closures, bundles
                    target = getattr(dst, pid)
                    target.clear()
                    for item in value:
                        target.new(item.socket_type, item.name)
            elif not prop.is_readonly:
                setattr(dst, pid, value)
            elif prop.type == 'POINTER' and value is not None:
                target = getattr(dst, pid)
                if isinstance(value, bpy.types.ColorRamp):
                    copy_ramp(value, target)
                elif isinstance(value, bpy.types.CurveMapping):
                    copy_curves(value, target)
                elif isinstance(value, (bpy.types.ImageUser, bpy.types.TexMapping,
                                        bpy.types.ColorMapping)):
                    copy_struct(value, target)
        except (AttributeError, TypeError, RuntimeError, ValueError):
            pass  # not settable in this mode of the node


def copy_ramp(src, dst):
    for pid in ("color_mode", "interpolation", "hue_interpolation"):
        setattr(dst, pid, getattr(src, pid))
    while len(dst.elements) > 1:
        dst.elements.remove(dst.elements[-1])
    for index, element in enumerate(src.elements):
        target = dst.elements[0] if index == 0 else dst.elements.new(element.position)
        target.position = element.position
        target.color = element.color


def copy_curves(src, dst):
    for pid in ("use_clip", "clip_min_x", "clip_min_y", "clip_max_x", "clip_max_y",
                "extend", "tone", "black_level", "white_level"):
        setattr(dst, pid, getattr(src, pid))
    for a, b in zip(src.curves, dst.curves):
        while len(b.points) > 2:
            b.points.remove(b.points[1])
        while len(b.points) < len(a.points):
            b.points.new(0.5, 0.5)
        for p, q in zip(a.points, b.points):
            q.location = p.location
            q.handle_type = p.handle_type
    dst.update()


def copy_nodes(src_tree, dst_tree):
    """Copy all nodes and links except outputs. Returns {source node name: copy}."""
    copies = {}
    for node in src_tree.nodes:
        if node.type == 'FRAME' or node.type.startswith('OUTPUT_') or TAG in node:
            continue
        copy = dst_tree.nodes.new(node.bl_idname)
        copy_struct(node, copy)
        copies[node.name] = copy
    for node in src_tree.nodes:  # repeat and closure zones
        paired = getattr(node, "paired_output", None)
        if paired is not None and node.name in copies:
            copies[node.name].pair_with_output(copies[paired.name])
    for name, copy in copies.items():
        node = src_tree.nodes[name]
        for a, b in ((node.inputs, copy.inputs), (node.outputs, copy.outputs)):
            for s, d in zip(a, b):
                if hasattr(s, "default_value"):
                    try:
                        d.default_value = s.default_value
                    except (TypeError, AttributeError, ValueError):
                        pass
    for link in src_tree.links:
        a, b = copies.get(link.from_node.name), copies.get(link.to_node.name)
        if a is None or b is None or link.is_muted:
            continue
        i = list(link.from_node.outputs).index(link.from_socket)
        j = list(link.to_node.inputs).index(link.to_socket)
        if i < len(a.outputs) and j < len(b.inputs):
            dst_tree.links.new(a.outputs[i], b.inputs[j])
    return copies


def copy_animation(src_tree, dst_tree, copies):
    """Keep keyframes and drivers of the override shader running in the group."""
    if dst_tree.animation_data:
        dst_tree.animation_data_clear()
    anim = src_tree.animation_data
    if anim is None:
        return
    for name, copy in copies.items():  # animation paths address nodes by name
        copy.name = name
    target = dst_tree.animation_data_create()
    if anim.action:
        target.action = anim.action
        if getattr(anim, "action_slot", None):
            target.action_slot = anim.action_slot
    for driver in anim.drivers:
        target.drivers.from_existing(src_driver=driver)


def original_output(tree):
    """The user's Material Output that the current render engine displays."""
    engine = 'CYCLES' if bpy.context.scene.render.engine == 'CYCLES' else 'EEVEE'
    best, best_rank = None, -1
    for node in tree.nodes:
        if node.type != 'OUTPUT_MATERIAL' or TAG in node:
            continue
        target = node.get(WAS_TARGET, node.target)
        active = node.is_active_output or WAS_ACTIVE in node
        rank = {engine: 4, 'ALL': 2}.get(target, 0) + active
        if rank > best_rank:
            best, best_rank = node, rank
    return best


def build_override_group(settings, group=None):
    """(Re)build the node group that holds the override shader."""
    material = settings.override_material
    if group is None:
        group = bpy.data.node_groups.new(".AMO Override", 'ShaderNodeTree')
        group[TAG] = True
        group["amo_main"] = True
        for name, kind in (("Surface", 'NodeSocketShader'), ("Volume", 'NodeSocketShader'),
                           ("Displacement", 'NodeSocketVector')):
            group.interface.new_socket(name, in_out='OUTPUT', socket_type=kind)
        group.interface.new_socket("Normal", in_out='INPUT', socket_type='NodeSocketVector')
    group.nodes.clear()

    out = group.nodes.new('NodeGroupOutput')
    tree = material.node_tree
    if tree is None:
        bsdf = group.nodes.new('ShaderNodeBsdfDiffuse')
        bsdf.inputs['Color'].default_value = material.diffuse_color
        group.links.new(bsdf.outputs[0], out.inputs['Surface'])
        return group

    copies = copy_nodes(tree, group)
    copy_animation(tree, group, copies)
    original = original_output(tree)
    if original is not None:
        for name in ("Surface", "Volume", "Displacement"):
            feeding = source(original.inputs[name])
            if feeding is not None:
                index = list(feeding.node.outputs).index(feeding)
                group.links.new(copies[feeding.node.name].outputs[index], out.inputs[name])
    if settings.keep_detail:
        normal_in = group.nodes.new('NodeGroupInput')
        for node in copies.values():
            normal = find_input(node, "normal", "geometry normal")
            if normal is not None and not normal.is_linked and any(
                    s.type == 'SHADER' for s in node.outputs):
                group.links.new(normal_in.outputs['Normal'], normal)
    return group


# -----------------------------------------------------------------------------
# Overriding and restoring one material
# -----------------------------------------------------------------------------

def is_overridden(material):
    tree = material.node_tree
    return tree is not None and any(TAG in n for n in tree.nodes)


def should_override(material, settings, excluded):
    if material == settings.override_material or material in excluded:
        return False
    if material.is_grease_pencil or getattr(material, "is_missing", False):
        return False
    if TAG in material:  # our own fill material
        return True
    tree = material.node_tree
    if tree is None or (not material.use_nodes and not is_overridden(material)):
        return True
    output = original_output(tree)
    if output is None:
        return True
    if output.inputs['Volume'].is_linked and source(output.inputs['Surface']) is None:
        return False  # smoke, fog, water volumes: a solid surface would hide the scene
    traits = shader_traits(output.inputs['Surface'])
    if 'HOLDOUT' in traits:
        return False
    if settings.keep_glass and 'GLASS' in traits:
        return False
    if settings.keep_lights and 'LIGHT' in traits:
        return False
    return True


def override_material(material, settings, group, extractor):
    if material.node_tree is None or not material.use_nodes:
        material[NO_NODES] = True
        material.use_nodes = True
    tree = material.node_tree
    original = original_output(tree)
    for node in tree.nodes:
        if node.type == 'OUTPUT_MATERIAL':
            if node.is_active_output:
                node[WAS_ACTIVE] = True
            if node.target != 'ALL':  # would win over the override output
                node[WAS_TARGET] = node.target
                node.target = 'ALL'

    inst = extractor.add(tree, 'ShaderNodeGroup')
    inst.node_tree = group
    inst.name = inst.label = "Material Override"
    x = max((n.location.x + n.width for n in tree.nodes if TAG not in n), default=0) + 80
    inst.location = (x, 300)

    output = extractor.add(tree, 'ShaderNodeOutputMaterial')
    output.location = (x + 400, 300)
    surface = inst.outputs['Surface']
    displacement = normal = None
    has_cutout = False

    if original is not None and settings.keep_cutouts:
        before = {n.name for n in tree.nodes}
        alpha = extractor.alpha(tree, original.inputs['Surface'])
        if hasattr(alpha, "node"):
            mix = extractor.add(tree, 'ShaderNodeMixShader')
            mix.location = (x + 200, 300)
            tree.links.new(alpha, mix.inputs[0])
            has_cutout = is_textured(upstream_types(mix.inputs[0]))
        if has_cutout:
            clear = extractor.add(tree, 'ShaderNodeBsdfTransparent')
            clear.location = (x, 200)
            tree.links.new(clear.outputs[0], mix.inputs[1])
            tree.links.new(surface, mix.inputs[2])
            surface = mix.outputs[0]
        else:
            for name in {n.name for n in tree.nodes} - before:
                tree.nodes.remove(tree.nodes[name])

    if settings.keep_detail:
        if original is not None:
            displacement = source(original.inputs['Displacement'])
            normal = extractor.normal(tree, original.inputs['Surface'])
        if normal is None:
            normal = extractor.add(tree, 'ShaderNodeNewGeometry').outputs['Normal']
        tree.links.new(normal, inst.inputs['Normal'])

    tree.links.new(surface, output.inputs['Surface'])
    tree.links.new(inst.outputs['Volume'], output.inputs['Volume'])
    tree.links.new(displacement or inst.outputs['Displacement'], output.inputs['Displacement'])
    output.is_active_output = True

    # A cutout or displaced material needs its own settings to keep working.
    wanted = () if has_cutout else SURFACE_SETTINGS
    if displacement is None:
        wanted += ("displacement_method",)
    changed = {}
    for name in wanted:
        old = getattr(material, name, None)
        new = getattr(settings.override_material, name, None)
        if old is not None and new is not None and old != new:
            changed[name] = old
            setattr(material, name, new)
    if changed:
        material[SETTINGS] = json.dumps(changed)


def restore_material(material):
    tree = material.node_tree
    if tree is not None:
        for node in [n for n in tree.nodes if TAG in n]:
            tree.nodes.remove(node)
        for node in tree.nodes:
            if WAS_TARGET in node:
                node.target = node[WAS_TARGET]
                del node[WAS_TARGET]
            if WAS_ACTIVE in node:
                node.is_active_output = True
                del node[WAS_ACTIVE]
    if SETTINGS in material:
        for name, value in json.loads(material[SETTINGS]).items():
            setattr(material, name, value)
        del material[SETTINGS]
    if NO_NODES in material:
        material.use_nodes = False
        del material[NO_NODES]


# -----------------------------------------------------------------------------
# Surfaces without any material
# -----------------------------------------------------------------------------

def geometry_data():
    for name in ("meshes", "curves", "metaballs", "hair_curves", "pointclouds"):
        yield from getattr(bpy.data, name, ())


def fill_empty_slots():
    """Give surfaces without a material a temporary one, so they get overridden."""
    fill = next((m for m in bpy.data.materials if TAG in m), None)

    def get_fill():
        nonlocal fill
        if fill is None:
            fill = bpy.data.materials.new(".AMO Fill")
            fill[TAG] = True
        return fill

    for data in geometry_data():
        if len(data.materials) == 0:
            data.materials.append(get_fill())
            data[ADDED_SLOT] = True
        else:
            for index, material in enumerate(data.materials):
                if material is None:
                    data.materials[index] = get_fill()
    for obj in bpy.data.objects:
        if obj.type in {'MESH', 'CURVE', 'SURFACE', 'FONT', 'META', 'CURVES', 'POINTCLOUD'}:
            for slot in obj.material_slots:
                if slot.link == 'OBJECT' and slot.material is None:
                    slot.material = get_fill()
    for group in bpy.data.node_groups:
        if group.bl_idname == 'GeometryNodeTree':
            for node in group.nodes:
                if node.type == 'SET_MATERIAL':
                    sock = node.inputs['Material']
                    if not sock.is_linked and sock.default_value is None:
                        sock.default_value = get_fill()

    # Geometry Nodes can output new geometry that has no material and ignores
    # the slots of the object's data, but it does use slots of the object itself.
    generated = [o for o in bpy.context.view_layer.objects if o.material_slots
                 and o.material_slots[0].link == 'DATA'
                 and any(m.type == 'NODES' and m.node_group for m in o.modifiers)]
    if generated:
        depsgraph = bpy.context.evaluated_depsgraph_get()
        for obj in generated:
            materials = getattr(obj.evaluated_get(depsgraph).data, "materials", None)
            if materials is not None and not any(materials):
                obj[WAS_DATA_LINK] = True
                obj.material_slots[0].link = 'OBJECT'
                obj.material_slots[0].material = get_fill()


def clear_empty_slots():
    # Deleting the fill material empties every place it was used.
    for material in [m for m in bpy.data.materials if TAG in m]:
        bpy.data.materials.remove(material)
    for obj in bpy.data.objects:
        if WAS_DATA_LINK in obj:
            del obj[WAS_DATA_LINK]
            if obj.material_slots and obj.material_slots[0].material is None:
                obj.material_slots[0].link = 'DATA'
    for data in geometry_data():
        if ADDED_SLOT in data:
            del data[ADDED_SLOT]
            if len(data.materials) == 1 and data.materials[0] is None:
                data.materials.clear()  # pop() would leave a slot on the objects


# -----------------------------------------------------------------------------
# Sync
# -----------------------------------------------------------------------------

_known_counts = None  # (materials, objects) at the last sync
_syncing = False
_has_v1_leftovers = False  # checked on load and undo, not on every redraw


def active_settings():
    """Settings of the scene whose override is on, or None."""
    for scene in bpy.data.scenes:
        settings = scene.advanced_material_override_settings
        if settings.is_active and settings.override_material:
            return settings
    return None


def counts():
    return len(bpy.data.materials), len(bpy.data.objects)


def restore_all():
    for material in bpy.data.materials:
        restore_material(material)
    clear_empty_slots()
    for group in [g for g in bpy.data.node_groups if TAG in g]:
        bpy.data.node_groups.remove(group)


def sync(rebuild=False):
    """Make every material match the settings. `rebuild` redoes existing overrides."""
    global _known_counts, _syncing
    if _syncing:
        return
    _syncing = True
    try:
        settings = active_settings()
        if settings is None:
            restore_all()
            return
        if rebuild:
            for material in bpy.data.materials:
                restore_material(material)
        if settings.override_material.node_tree:
            restore_material(settings.override_material)
        group = next((g for g in bpy.data.node_groups if "amo_main" in g), None)
        if group is None or rebuild:
            group = build_override_group(settings, group)
        fill_empty_slots()

        excluded = {item.material for item in settings.exclude_materials if item.material}
        extractor = Extractor()
        for material in bpy.data.materials:
            wanted = should_override(material, settings, excluded)
            if wanted != is_overridden(material):
                if wanted:
                    override_material(material, settings, group, extractor)
                else:
                    restore_material(material)
        for unused in [g for g in bpy.data.node_groups
                       if TAG in g and "amo_main" not in g and g.users == 0]:
            bpy.data.node_groups.remove(unused)
    finally:
        _known_counts = counts()
        _syncing = False


def refresh_shader():
    """The override material was edited: update the shared group only."""
    settings = active_settings()
    group = next((g for g in bpy.data.node_groups if "amo_main" in g), None)
    if settings and group:
        build_override_group(settings, group)


# -----------------------------------------------------------------------------
# Handlers
# -----------------------------------------------------------------------------

_pending = set()


def run_pending():
    if bpy.app.is_job_running('RENDER'):
        return 0.5  # never edit materials under a running render
    jobs = set(_pending)
    _pending.clear()
    if 'SYNC' in jobs:
        sync()
    if 'SHADER' in jobs:
        refresh_shader()
    return None


def schedule(job):
    _pending.add(job)
    if not bpy.app.timers.is_registered(run_pending):
        bpy.app.timers.register(run_pending, first_interval=0.1)


@persistent
def on_depsgraph_update(scene, depsgraph):
    if _syncing:
        return
    settings = active_settings()
    if settings is None:
        return
    if counts() != _known_counts:
        schedule('SYNC')
    if depsgraph.id_type_updated('MATERIAL') or depsgraph.id_type_updated('NODETREE'):
        override = settings.override_material
        for update in depsgraph.updates:
            if update.id.original in (override, override.node_tree):
                schedule('SHADER')
                break


@persistent
def on_state_change(*_args):
    """After undo, redo, load, save."""
    global _has_v1_leftovers
    sync()
    _has_v1_leftovers = next(v1_leftovers(), None) is not None


@persistent
def on_import(*_args):
    schedule('SYNC')


@persistent
def on_save_pre(*_args):
    """Files are always written with the original materials."""
    if active_settings():
        restore_all()


HANDLERS = (
    ("depsgraph_update_post", on_depsgraph_update),
    ("undo_post", on_state_change),
    ("redo_post", on_state_change),
    ("load_post", on_state_change),
    ("save_pre", on_save_pre),
    ("save_post", on_state_change),
    ("save_post_fail", on_state_change),
    ("blend_import_post", on_import),
)


# -----------------------------------------------------------------------------
# Settings
# -----------------------------------------------------------------------------

def update_rebuild(self, _context):
    if self.is_active:
        sync(rebuild=True)


def update_picker(self, _context):
    if self.selected_material:
        add_excluded(self, [self.selected_material])
        self.selected_material = None


def add_excluded(settings, materials):
    present = {item.material for item in settings.exclude_materials}
    added = 0
    for material in materials:
        if material and material not in present and TAG not in material:
            settings.exclude_materials.add().material = material
            present.add(material)
            added += 1
    if added and settings.is_active:
        sync()
    return added


class MaterialExcludeItem(bpy.types.PropertyGroup):
    material: bpy.props.PointerProperty(type=bpy.types.Material, name="Material")


class MaterialOverrideSettings(bpy.types.PropertyGroup):
    is_active: bpy.props.BoolProperty(options={'HIDDEN'})
    override_material: bpy.props.PointerProperty(
        type=bpy.types.Material, name="Override Material",
        description="Shader shown on everything. Left empty, a neutral clay is created",
        poll=lambda self, material: TAG not in material and not material.is_grease_pencil,
        update=update_rebuild)
    exclude_materials: bpy.props.CollectionProperty(type=MaterialExcludeItem)
    exclude_materials_index: bpy.props.IntProperty()
    selected_material: bpy.props.PointerProperty(
        type=bpy.types.Material, name="Exclude Material",
        description="Pick a material to add it to the exclude list",
        poll=lambda self, material: TAG not in material,
        update=update_picker)
    keep_glass: bpy.props.BoolProperty(
        name="Glass", default=True, update=update_rebuild,
        description="Leave glass and other see-through materials alone, so light still gets in")
    keep_lights: bpy.props.BoolProperty(
        name="Lights", default=True, update=update_rebuild,
        description="Leave emissive materials alone, so they keep lighting the scene")
    keep_cutouts: bpy.props.BoolProperty(
        name="Cutouts", default=True, update=update_rebuild,
        description="Keep opacity maps, so leaves and fences keep their shape")
    keep_detail: bpy.props.BoolProperty(
        name="Bump & Displacement", default=False, update=update_rebuild,
        description="Keep each material's own normal, bump and displacement under the override")


# -----------------------------------------------------------------------------
# Operators
# -----------------------------------------------------------------------------

class OBJECT_OT_apply_material_override(bpy.types.Operator):
    """Show the override material on everything in this file"""
    bl_idname = "object.apply_material_override"
    bl_label = "Apply Override"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return active_settings() is None

    def execute(self, context):
        settings = context.scene.advanced_material_override_settings
        if settings.override_material is None:
            clay = bpy.data.materials.get("Clay") or bpy.data.materials.new("Clay")
            if not clay.users:
                if clay.node_tree is None:
                    clay.use_nodes = True
                clay.diffuse_color = (0.6, 0.6, 0.6, 1.0)
                for node in clay.node_tree.nodes:
                    if node.type == 'BSDF_PRINCIPLED':
                        node.inputs['Base Color'].default_value = (0.6, 0.6, 0.6, 1.0)
                        node.inputs['Roughness'].default_value = 0.8
            settings.override_material = clay
        settings.is_active = True
        sync(rebuild=True)
        done = sum(1 for m in bpy.data.materials if TAG not in m and is_overridden(m))
        self.report({'INFO'}, f"{done} materials overridden")
        return {'FINISHED'}


class OBJECT_OT_cancel_material_override(bpy.types.Operator):
    """Show the original materials again"""
    bl_idname = "object.cancel_material_override"
    bl_label = "Cancel Override"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return active_settings() is not None

    def execute(self, context):
        for scene in bpy.data.scenes:
            scene.advanced_material_override_settings.is_active = False
        sync()
        return {'FINISHED'}


class MATERIAL_OT_exclude_selected(bpy.types.Operator):
    """Add all materials of the selected objects to the exclude list"""
    bl_idname = "material.exclude_selected"
    bl_label = "Exclude Selected Objects' Materials"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        # Evaluated objects, so Geometry Nodes materials and instances count too.
        depsgraph = context.evaluated_depsgraph_get()
        selected = set(context.selected_objects)
        materials = {}
        for inst in depsgraph.object_instances:
            owner = inst.parent if inst.is_instance else inst.object
            if owner is None or owner.original not in selected:
                continue
            obj = inst.object
            slots = [s.material for s in obj.material_slots]
            for material in (*slots, *getattr(obj.data, "materials", ())):
                if material:
                    materials[material.original.name_full] = material.original
        settings = context.scene.advanced_material_override_settings
        added = add_excluded(settings, materials.values())
        self.report({'INFO'}, f"{added} materials added")
        return {'FINISHED'}


class MATERIAL_OT_list_action(bpy.types.Operator):
    """Edit the exclude list"""
    bl_idname = "material.list_action"
    bl_label = "Edit Exclude List"
    bl_options = {'REGISTER', 'UNDO'}

    action: bpy.props.EnumProperty(items=(
        ('REMOVE', "Remove", ""), ('SORT', "Sort", ""), ('CLEAR', "Clear", ""),
    ))

    @classmethod
    def description(cls, _context, properties):
        return {'REMOVE': "Remove the highlighted material from the list",
                'SORT': "Sort the list alphabetically",
                'CLEAR': "Empty the list"}[properties.action]

    def execute(self, context):
        settings = context.scene.advanced_material_override_settings
        items = settings.exclude_materials
        index = settings.exclude_materials_index
        if self.action == 'REMOVE':
            if not 0 <= index < len(items):
                return {'CANCELLED'}
            items.remove(index)
            settings.exclude_materials_index = max(0, min(index, len(items) - 1))
        elif self.action == 'CLEAR':
            items.clear()
        else:
            materials = sorted({i.material for i in items if i.material},
                               key=lambda m: m.name_full.lower())
            items.clear()
            for material in materials:
                items.add().material = material
        if settings.is_active:
            sync()
        return {'FINISHED'}


def slot_is_used(data, index):
    if isinstance(data, bpy.types.Mesh):
        if data.is_editmode:
            return True
        indices = np.empty(len(data.polygons), dtype=np.int32)
        data.polygons.foreach_get("material_index", indices)
        # Indices past the last slot display the last slot.
        return bool((np.minimum(indices, len(data.materials) - 1) == index).any())
    if isinstance(data, bpy.types.TextCurve):
        return any(c.material_index == index for c in data.body_format)
    if isinstance(data, bpy.types.Curve):
        return any(s.material_index == index for s in data.splines)
    return index == 0


class OBJECT_OT_delete_empty_material_slots(bpy.types.Operator):
    """Remove empty material slots that no face relies on"""
    bl_idname = "object.delete_empty_material_slots"
    bl_label = "Purge Empty Material Slots"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return active_settings() is None

    def execute(self, context):
        users = {}
        for obj in bpy.data.objects:  # all users, since slots are shared
            if obj.data is not None and obj.material_slots:
                users.setdefault(obj.data, []).append(obj)
        local = {o.data for o in context.scene.objects if o.data and o.data.library is None}
        removed = kept = 0
        for data in local & users.keys():
            if not hasattr(data, "materials"):
                continue
            # Slots an object fills itself count as filled.
            empty = [i for i, m in enumerate(data.materials) if m is None and
                     not any(o.material_slots[i].material for o in users[data])]
            if len(empty) < len(data.materials):
                used = [i for i in empty if slot_is_used(data, i)]
                kept += len(used)
                empty = [i for i in empty if i not in used]
            if len(empty) == len(data.materials):
                data.materials.clear()  # pop() would leave a slot on the objects
            else:
                for index in reversed(empty):
                    data.materials.pop(index=index)
            removed += len(empty)
        message = f"Removed {removed} empty slots"
        if kept:
            message += f", kept {kept} that faces are assigned to"
        self.report({'INFO'}, message)
        return {'FINISHED'}


class OBJECT_OT_purge_duplicate_geometry(bpy.types.Operator):
    """Delete mesh objects that sit exactly on top of an identical one"""
    bl_idname = "object.purge_duplicate_geometry"
    bl_label = "Purge Duplicate Geometry"
    bl_options = {'REGISTER', 'UNDO'}

    TOLERANCE = 1e-4

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and active_settings() is None

    @staticmethod
    def signature(obj):
        """Everything but position that must match for two objects to look the same."""
        mesh = obj.data
        modifiers = []
        for mod in obj.modifiers:
            values = [mod.type, mod.show_render, mod.show_viewport]
            for prop in mod.bl_rna.properties:
                if prop.type in {'BOOLEAN', 'INT', 'FLOAT', 'ENUM', 'POINTER'} and \
                        prop.identifier not in {'is_active', 'show_expanded', 'execution_time',
                                                'persistent_uid', 'rna_type'}:
                    value = getattr(mod, prop.identifier, None)
                    if getattr(prop, "is_array", False):
                        value = [x for x in np.ravel(value)]
                    values.append(repr(value))
            if mod.type == 'NODES':
                values.append(repr([(k, repr(mod[k])) for k in sorted(mod.keys())]))
            modifiers.append(repr(values))
        return (len(mesh.vertices), len(mesh.edges), len(mesh.polygons),
                tuple(s.material.name_full if s.material else None for s in obj.material_slots),
                tuple(modifiers))

    @staticmethod
    def world_points(obj):
        points = np.empty(len(obj.data.vertices) * 3, dtype=np.float32)
        obj.data.vertices.foreach_get("co", points)
        matrix = np.array(obj.matrix_world)
        return points.reshape(-1, 3) @ matrix[:3, :3].T + matrix[:3, 3]

    def same_place(self, a, b):
        if a.shape != b.shape:
            return False
        if np.abs(a - b).max() < self.TOLERANCE:
            return True
        # Same shape, different vertex order: each point needs a partner.
        tree = KDTree(len(b))
        for i, point in enumerate(b):
            tree.insert(point, i)
        tree.balance()
        partners = {i for point in a for _, i, dist in [tree.find(point)] if dist < self.TOLERANCE}
        return len(partners) == len(b)

    def execute(self, context):
        buckets = {}
        for obj in context.scene.objects:
            if obj.type == 'MESH' and len(obj.data.vertices) and not obj.data.shape_keys:
                buckets.setdefault(self.signature(obj), []).append(obj)

        doomed, skipped = [], 0
        for objects in buckets.values():
            if len(objects) < 2:
                continue
            # The visible one survives, then the one other objects depend on.
            objects.sort(key=lambda o: (o.hide_render, not o.visible_get(), not o.children))
            centers = [self.world_points(o).mean(axis=0) for o in objects]
            tree = KDTree(len(objects))
            for i, center in enumerate(centers):
                tree.insert(center, i)
            tree.balance()
            gone = set()
            for i, obj in enumerate(objects):
                if i in gone:
                    continue
                near = [j for _, j, _ in tree.find_range(Vector(centers[i]), self.TOLERANCE * 2)
                        if j > i and j not in gone]
                points = self.world_points(obj) if near else None
                for j in near:
                    other = objects[j]
                    if not self.same_place(points, self.world_points(other)):
                        continue
                    if other.children or other.library or other.override_library:
                        skipped += 1
                        continue
                    gone.add(j)
                    doomed.append(other)
        bpy.data.batch_remove(doomed)
        message = f"Removed {len(doomed)} duplicate objects"
        if skipped:
            message += f", kept {skipped} that are parents or linked"
        self.report({'INFO'}, message)
        return {'FINISHED'}


# -----------------------------------------------------------------------------
# Files saved by version 1 with the override still on
# -----------------------------------------------------------------------------

V1_KEYS = ("_original_materials", "_original_geom_node_materials", "_had_no_materials")


def v1_leftovers():
    """Objects whose slots still hold a version 1 override."""
    for obj in bpy.data.objects:
        if "_original_materials" not in obj:
            continue
        for slot, name in zip(obj.material_slots, json.loads(obj["_original_materials"])):
            if (slot.material.name if slot.material else None) != name:
                yield obj
                break


class OBJECT_OT_restore_v1_override(bpy.types.Operator):
    """Bring back the materials version 1 stored in this file. Undoes any material reassigned since"""
    bl_idname = "object.restore_v1_material_override"
    bl_label = "Restore Version 1 Override"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return active_settings() is None

    def execute(self, context):
        get = bpy.data.materials.get
        missing = set()
        for obj in bpy.data.objects:
            if "_original_materials" in obj:
                names = json.loads(obj["_original_materials"])
                for slot, name in zip(obj.material_slots, names):
                    if name and get(name) is None:
                        missing.add(name)
                    else:
                        slot.material = get(name) if name else None
            nodes = json.loads(obj.get("_original_geom_node_materials", "{}"))
            for mod in obj.modifiers:
                if nodes and mod.type == 'NODES' and mod.node_group:
                    for node in mod.node_group.nodes:
                        if node.type == 'SET_MATERIAL' and get(nodes.get(node.name, "")):
                            node.inputs['Material'].default_value = get(nodes[node.name])
            for key in [k for k in obj.keys() if k in V1_KEYS or k.startswith("_empty_slot_")]:
                del obj[key]
        for scene in bpy.data.scenes:
            for key in ("override_active", "override_material", "exclude_materials",
                        "keep_generic_material"):
                if key in scene:
                    del scene[key]
        if missing:
            self.report({'WARNING'}, "Not in this file any more: " + ", ".join(sorted(missing)))
        else:
            self.report({'INFO'}, "Original materials restored")
        global _has_v1_leftovers
        _has_v1_leftovers = False
        return {'FINISHED'}


# -----------------------------------------------------------------------------
# UI
# -----------------------------------------------------------------------------

class MATERIAL_UL_override_exclude(bpy.types.UIList):
    bl_idname = "MATERIAL_UL_override_exclude"

    def draw_item(self, context, layout, data, item, icon, active_data, active_propname):
        if item.material:
            layout.label(text=item.material.name, icon_value=layout.icon(item.material))
        else:
            layout.label(text="Deleted material", icon='ERROR')


class OverridePanel:
    bl_label = "Advanced Material Override"
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        # While an override is on, always show the settings that drive it.
        active = active_settings()
        settings = active or context.scene.advanced_material_override_settings

        layout.prop(settings, "override_material", text="Override")

        row = layout.row(align=True)
        row.scale_y = 1.3
        if active:
            row.alert = True
            row.operator("object.cancel_material_override", icon='CANCEL')
        else:
            row.operator("object.apply_material_override", icon='MATERIAL')

        col = layout.column(heading="Keep", align=True)
        col.use_property_split = True
        col.use_property_decorate = False
        col.prop(settings, "keep_glass")
        col.prop(settings, "keep_lights")
        col.prop(settings, "keep_cutouts")
        col.prop(settings, "keep_detail")

        layout.label(text="Exclude")
        row = layout.row()
        row.template_list("MATERIAL_UL_override_exclude", "", settings, "exclude_materials",
                          settings, "exclude_materials_index", rows=3)
        col = row.column(align=True)
        col.operator("material.list_action", icon='REMOVE', text="").action = 'REMOVE'
        col.operator("material.list_action", icon='SORTALPHA', text="").action = 'SORT'
        col.operator("material.list_action", icon='X', text="").action = 'CLEAR'
        row = layout.row(align=True)
        row.prop(settings, "selected_material", text="", icon='ADD')
        row.operator("material.exclude_selected", text="From Selection", icon='RESTRICT_SELECT_OFF')

        layout.separator()
        col = layout.column(align=True)
        col.operator("object.delete_empty_material_slots", icon='TRASH')
        col.operator("object.purge_duplicate_geometry", icon='MESH_DATA')
        if active is None and _has_v1_leftovers:
            col.operator("object.restore_v1_material_override", icon='RECOVER_LAST')


class MATERIAL_PT_override_panel(OverridePanel, bpy.types.Panel):
    bl_idname = "MATERIAL_PT_advanced_override_panel"
    bl_context = 'material'


class VIEWLAYER_PT_override_panel(OverridePanel, bpy.types.Panel):
    # The Material tab disappears when a camera, light or empty is active.
    bl_idname = "VIEWLAYER_PT_advanced_override_panel"
    bl_context = 'view_layer'


# -----------------------------------------------------------------------------
# Registration
# -----------------------------------------------------------------------------

classes = (
    MaterialExcludeItem,
    MaterialOverrideSettings,
    MATERIAL_UL_override_exclude,
    OBJECT_OT_apply_material_override,
    OBJECT_OT_cancel_material_override,
    MATERIAL_OT_exclude_selected,
    MATERIAL_OT_list_action,
    OBJECT_OT_delete_empty_material_slots,
    OBJECT_OT_purge_duplicate_geometry,
    OBJECT_OT_restore_v1_override,
    MATERIAL_PT_override_panel,
    VIEWLAYER_PT_override_panel,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.advanced_material_override_settings = bpy.props.PointerProperty(
        type=MaterialOverrideSettings)
    for name, function in HANDLERS:
        handlers = getattr(bpy.app.handlers, name, None)
        if handlers is not None:
            handlers.append(function)
    schedule('SYNC')  # enabled while a file with an active override is open


def unregister():
    if bpy.app.timers.is_registered(run_pending):
        bpy.app.timers.unregister(run_pending)
    _pending.clear()
    for name, function in HANDLERS:
        handlers = getattr(bpy.app.handlers, name, None)
        if handlers is not None and function in handlers:
            handlers.remove(function)
    restore_all()
    del bpy.types.Scene.advanced_material_override_settings
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()
