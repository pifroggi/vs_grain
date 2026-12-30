
# Script by pifroggi https://github.com/pifroggi/vs_grain
# or tepete and pifroggi on Discord

import warnings
import vapoursynth as vs
from ctypes import c_float
from math import ceil, exp, floor, isfinite, pi, sqrt

core = vs.core

def _opacity_expr(opacity_dark, opacity_mid, opacity_bright, peak=1.0):
    thresh1, thresh2, thresh3, thresh4 = 0.176, 0.333, 0.549, 0.784
    span1 = (thresh2 - thresh1) * peak
    span2 = (thresh4 - thresh3) * peak
    ramp1 = f"x {thresh1 * peak} - {span1} / 0 max 1 min {opacity_mid - opacity_dark} * {opacity_dark} +"
    ramp2 = f"x {thresh3 * peak} - {span2} / 0 max 1 min {opacity_bright - opacity_mid} * {opacity_mid} +"
    return f"x {thresh2 * peak} < {ramp1} x {thresh3 * peak} < {opacity_mid} {ramp2} ? ?"

def _fgrain_blur(clip, sigma=0.8, planes=None):
    # gauss blur that scales like fgrain's blur
    fgrain_sigma = sigma * sigma
    if fgrain_sigma <= 0:
        return clip
    
    radius = max(1, ceil(fgrain_sigma * 3))
    matrix = [1023.0 * exp(-(x*x) / (2*fgrain_sigma*fgrain_sigma)) for x in range(-radius, radius + 1)]
    return clip.std.Convolution(matrix=matrix, divisor=sum(matrix), planes=planes, mode="hv")

def _fast_check(width, height, iterations, size, blur):
    # match vszip check including float32 grid rounding
    radius = c_float(size).value
    spread = c_float(blur).value ** 2
    step = c_float(1.0 / ceil(c_float(1.0 / radius).value)).value
    min_cells = ceil(radius * sqrt(2 * pi) / step)
    cells = max(min_cells, ceil(max(0.25, spread / 8) / step - 1e-6))
    if cells > floor(spread / (2 * step)):
        return f"blur={blur} is too low for size={size}"
    if cells > 256:
        return f"size={size} is too small for blur={blur}"

    bin_size = cells * step
    variance = spread * spread - bin_size * bin_size / 12
    if pi * radius * radius / (bin_size * bin_size) > 0.5 or variance <= 0:
        return f"size={size} and blur={blur} are incompatible"

    # include filter border on both sides of the frame
    reach = 3.5 * sqrt(variance)
    start = floor(-reach / bin_size - 0.5) - 1
    end_x = ceil((width - 1 + reach) / bin_size - 0.5) + 1
    end_y = ceil((height - 1 + reach) / bin_size - 0.5) + 1
    cols, rows = end_x - start + 1, end_y - start + 1
    if (max(cols, width) * rows >= 2**27 or rows >= 4 * 65535 or
            max(end_x + 1, end_y + 1, -start) * cells >= 2**31 - 1):
        return f"the resolution ({width}x{height}) is too high for these settings"

    # minimum bin size and spread/8 bound keep tiles within the 15872 byte shader
    tile_width = ceil((127 + 2 * reach) / bin_size) + 3
    work = tile_width / (128 / bin_size) * cols * rows * cells * cells
    if work > max(400, 16 * iterations) * width * height:
        return f"iterations={iterations} is too low for these settings"
    return None


def fgrain(clip: vs.VideoNode, iterations: int = 800, size: float = 0.1, deviation: float = 0.0, blur: float = 0.8, opacity: float | list[float] = 1.5, fast: bool = True) -> vs.VideoNode:
    """Realistic film grain generator. Grain is only applied to luma.

    Args:
        clip: Clip to apply grain to. Must be in YUV or GRAY format. Can be CPU or GPU residency.
        iterations: Higher values look more realistic. Lower values are faster but result in grain that looks less natural.
        size: Average size of grain particles.
        deviation: Deviation of size, or how much variation there is in the size of grain particles. High values can cause bad outputs, use with caution.
        blur: Blur strength to generate smoother grain.
        opacity: Opacity of grain. Can be a list for `[shadows, midtones, highlights]`, or a single value for everything. Can go above `1.0`.
        fast: Uses a much faster approximate grain generation algorithm whenever possible. Will warn if the current settings don't allow that.
    """
    
    # checks
    if not isinstance(clip, vs.VideoNode):
        raise TypeError("vs_grain.fgrain: Clip must be a vapoursynth clip.")
    if clip.format.id  == vs.PresetVideoFormat.NONE or clip.width  == 0 or clip.height  == 0:
        raise TypeError("vs_grain.fgrain: Clip must have constant format and dimensions.")
    if clip.format.color_family not in (vs.YUV, vs.GRAY):
        raise ValueError("vs_grain.fgrain: Clip must be in YUV or GRAY format.")
    if not isinstance(iterations, int) or isinstance(iterations, bool):
        raise TypeError("vs_grain.fgrain: Number of iterations must be an integer.")
    if iterations < 1:
        raise ValueError("vs_grain.fgrain: Number of iterations must be at least 1.")
    if size <= 0:
        raise ValueError("vs_grain.fgrain: Grain size must be larger than 0.")
    if deviation < 0:
        raise ValueError("vs_grain.fgrain: Grain deviation can not be negative.")
    if blur < 0:
        raise ValueError("vs_grain.fgrain: Blur strength can not be negative.")
    if not isinstance(fast, bool):
        raise TypeError("vs_grain.fgrain: Fast must be either True or False.")
    if not isinstance(opacity, (list, tuple)):
        opacity = (opacity,) * 3
    if len(opacity) != 3:
        raise ValueError("vs_grain.fgrain: Opacity must be a single value, or a list for [shadows, midtones, highlights].")
    opacities = tuple(map(float, opacity))
    if not all(isfinite(x) and x >= 0.0 for x in opacities):
        raise ValueError("vs_grain.fgrain: Opacity values must be finite and not negative.")
    if fast:
        reason = _fast_check(clip.width, clip.height, iterations, size, blur)
        if reason:
            warnings.warn(f"vs_grain.fgrain: Fast mode is unavailable because {reason}. Falling back to exact mode.", UserWarning, stacklevel=2)
    
    if max(opacities) == 0.0:
        return clip
    
    # get luma plane
    luma = clip
    if clip.format.color_family == vs.YUV:
        luma = core.std.ShufflePlanes(luma, 0, vs.GRAY)
    
    # convert to float
    luma_format = luma.format.id
    if luma.format.id != vs.GRAYS:
        luma = core.resize.Point(luma, format=vs.GRAYS)
    
    # generate grain
    luma_grain = core.zexpr.PropExpr(luma, lambda: dict(FGRAIN_SEED_OFFSET="N width *"))
    luma_grain = core.std.GPUUpload(luma_grain)
    luma_grain = core.vszip.FGrain(luma_grain, num_iterations=iterations, grain_radius_mean=size, grain_radius_std=deviation, sigma=blur, mode=0 if fast else 1)

    # download if input is cpu
    if not clip.gpu_resident:
        luma_grain = core.std.GPUDownload(luma_grain)
    
    # merge grain
    uniform = len(set(opacities)) == 1
    if uniform and opacities[0] <= 1.0:
        luma_grain = core.std.Merge(luma, luma_grain, weight=opacities[0])
    else:
        weight = str(opacities[0]) if uniform else _opacity_expr(*opacities)
        luma_grain = core.zexpr.Expr([luma, luma_grain], expr=f"x y x - {weight} * +")
    
    # convert back
    if luma_grain.format.id != luma_format:
        luma_grain = core.resize.Point(luma_grain, format=luma_format)
    
    # merge
    if clip.format.color_family == vs.YUV:
        return core.std.ShufflePlanes(clips=[luma_grain, clip, clip], planes=[0, 1, 2], colorfamily=vs.YUV, prop_src=clip)
    return luma_grain


def overlay(clip: vs.VideoNode, grain: vs.VideoNode, blend_mode: str = "overlay", size: float = 1.0, blur: float = 0.0, opacity: float | list[float] = 1.0, planes: int | list[int] | None = None) -> vs.VideoNode:
    """Overlays a grain clip on top of a base clip. Automatically loops the grain clip, crops if too large or stacks if too small.

    Args:
        clip: Clip to apply grain to. Must be in YUV or GRAY format. Can be CPU or GPU residency.
        grain: Grain on a 50% gray background. Must be the same format and residency as the base clip.
        blend_mode: Method used to blend the grain clip with the base clip.
            * `grainshow` Shows the grain without blending.  
            * `grainmerge` Grain is applied everywhere with the same impact.  
            * `grainextract` Inverse of grainmerge. Removes grain added via grainmerge.  
            * `overlay` Grain has strongest impact in midtones and fades toward shadows/highlights.  
            * `hardlight` Opposite of overlay, meaning grain gets stronger toward shadows/highlights.  
            * `softlight` Similar to overlay, but dark grains get weaker in shadows and bright grains get weaker in highlights.  
            * `vividlight` Dark grains get stronger in shadows and bright grains get stronger in highlights.
        size: Multiplicator to resize grain clip.
        blur: Blur strength to smooth the grain by blurring the grain clip.
        opacity: Opacity of grain. Can be a list for `[shadows, midtones, highlights]`, or a single value for everything. Can go above `1.0`.
        planes: Which planes should be affected by the grain clip. Any unmentioned planes will simply be copied.
            If nothing is set, the grain will be applied to all planes.
    """

    # checks
    if not isinstance(clip, vs.VideoNode):
        raise TypeError("vs_grain.overlay: Clip must be a vapoursynth clip.")
    if not isinstance(grain, vs.VideoNode):
        raise TypeError("vs_grain.overlay: Grain must be a vapoursynth clip.")
    if clip.format.id  == vs.PresetVideoFormat.NONE or clip.width  == 0 or clip.height  == 0:
        raise TypeError("vs_grain.overlay: Clip must have constant format and dimensions.")
    if grain.format.id == vs.PresetVideoFormat.NONE or grain.width == 0 or grain.height == 0:
        raise TypeError("vs_grain.overlay: Grain must have constant format and dimensions.")
    if clip.format.color_family  not in (vs.YUV, vs.GRAY):
        raise ValueError("vs_grain.overlay: Clip must be in YUV or GRAY format.")
    if grain.format.color_family not in (vs.YUV, vs.GRAY):
        raise ValueError("vs_grain.overlay: Grain must be in YUV or GRAY format.")
    if clip.format.id != grain.format.id:
        raise ValueError("vs_grain.overlay: Base clip and grain clip must have the same format.")
    if clip.gpu_resident != grain.gpu_resident:
        raise ValueError("vs_grain.overlay: Base clip and grain clip must be on the same device. CPU and GPU clips can not be mixed.")
    if not (0.1 <= size <= 10.0):
        raise ValueError("vs_grain.overlay: Size factor must be in the 0.1-10 range with 1.0 meaning no resizing.")
    if blur < 0:
        raise ValueError("vs_grain.overlay: Blur strength can not be negative.")
    if blur > 2:
        raise ValueError("vs_grain.overlay: Blur strength can not be larger than 2.0. Increase size instead.")
    
    if not isinstance(opacity, (list, tuple)):
        opacity = (opacity,) * 3
    if len(opacity) != 3:
        raise ValueError("vs_grain.overlay: Opacity must be a single value, or a list for [shadows, midtones, highlights].")
    opacities = tuple(map(float, opacity))
    if not all(isfinite(x) and x >= 0.0 for x in opacities):
        raise ValueError("vs_grain.overlay: Opacity values must be finite and not negative.")
    num_planes = clip.format.num_planes
    if planes is None:
        planes = list(range(num_planes))
    if isinstance(planes, int):
        planes = [planes]
    if num_planes == 1:
        planes = [0]
    if not all(isinstance(p, int) and not isinstance(p, bool) for p in planes):
        raise TypeError("vs_grain.overlay: Plane indices must be integers.")
    if any(p < 0 or p >= num_planes for p in planes):
        raise ValueError("vs_grain.overlay: Invalid plane index specified.")
    
    if max(opacities) == 0.0:
        return clip
    
    sub_w = 1 << clip.format.subsampling_w
    sub_h = 1 << clip.format.subsampling_h
    
    # set peaks
    int_format = clip.format.sample_type == vs.INTEGER
    factor = 1 << clip.format.bits_per_sample if int_format else 1.0
    neutral = factor // 2 if int_format else 0.5
    peak = factor - 1 if int_format else 1.0

    # resize grain
    if size != 1.0:
        new_w = max(sub_w, (round(grain.width  * size) // sub_w) * sub_w)
        new_h = max(sub_h, (round(grain.height * size) // sub_h) * sub_h)
        grain = core.resize.Bilinear(grain, width=new_w, height=new_h)
    
    # stack grain if too small
    stack_h = -(-clip.width  // grain.width)
    stack_v = -(-clip.height // grain.height)
    if stack_h > 1:
        grain = core.std.StackHorizontal([grain] * stack_h)
    if stack_v > 1:
        grain = core.std.StackVertical([grain]   * stack_v)
    
    # crop stacked grain to clip dimensions
    crop_w = grain.width  - clip.width
    crop_h = grain.height - clip.height
    if crop_w or crop_h:
        left  = (crop_w // 2) // sub_w * sub_w
        top   = (crop_h // 2) // sub_h * sub_h
        grain = core.std.CropAbs(grain, left=left, top=top, width=clip.width, height=clip.height)
    
    # blur grain
    if blur != 0:
        grain = _fgrain_blur(grain, sigma=blur, planes=planes)
    
    # loop or trim grain to match clip
    if grain.num_frames < clip.num_frames:
        grain = core.std.Loop(grain, times=-(-clip.num_frames // grain.num_frames))
    if grain.num_frames > clip.num_frames:
        grain = grain[:clip.num_frames]
    
    # blend modes exprs based on havsfunc https://github.com/HomeOfVapourSynthEvolution/havsfunc
    blend_exprs = {
        "grainshow":      "{Y}",
        "grainmerge":     "{X} {Y} + {neutral} -",
        "grainextract":   "{X} {Y} - {neutral} +",
        "overlay":        "{X} {neutral} < 2 {X} {Y} * {peak} / * {peak} 2 {peak} {X} - {peak} {Y} - * {peak} / * - ?",
        "hardlight":      "{Y} {neutral} < 2 {Y} {X} * {peak} / * {peak} 2 {peak} {Y} - {peak} {X} - * {peak} / * - ?",
        "softlight":      "{Y} {neutral} > {X} {peak} {X} - {Y} {neutral} - * {neutral} / 0.5 {X} {neutral} - abs {peak} / - * + {X} {X} {neutral} {Y} - {neutral} / * 0.5 {X} {neutral} - abs {peak} / - * - ? 2 * {X} -",
        "vividlight":     "{Y} {neutral} < {Y} 0 <= 2 {Y} * {peak} {peak} {X} - {factor} * 2 {Y} * / - ? 2 {Y} {neutral} - * {peak} >= 2 {Y} {neutral} - * {X} {factor} * {peak} 2 {Y} {neutral} - * - / ? ?",
    }
    try:
        blend_expr = blend_exprs[blend_mode]
    except KeyError:
        raise ValueError("vs_grain.overlay: Invalid blend mode specified.")

    # build exprs and blend
    blend = blend_expr.format(X="x", Y="y", neutral=neutral, peak=peak, factor=factor)
    chroma = blend
    if not int_format and num_planes > 1:
        shifted = blend_expr.format(X="xs@", Y="ys@", neutral=neutral, peak=peak, factor=factor)
        chroma = f"x 0.5 + xs! y 0.5 + ys! {shifted} 0.5 -"
    inputs = [clip, grain]
    weight = opacities[0]
    if len(set(opacities)) > 1:
        weight = _opacity_expr(*opacities, peak=peak)
        if 1 in planes or 2 in planes:
            luma = core.std.ShufflePlanes(clip, 0, vs.GRAY)
            mask = core.zexpr.Expr(luma, expr=weight, format=vs.GRAYS)
            mask = core.std.ShufflePlanes(mask, [0, 0, 0], vs.YUV)
            mask = core.resize.Point(mask, format=clip.format.replace(sample_type=vs.FLOAT, bits_per_sample=32))
            inputs.append(mask)
            weight = "z"

    exprs = [""] * num_planes
    for plane in planes:
        result = blend if plane == 0 else chroma
        if weight != 1.0:
            result = f"x {result} x - {weight} * +"
        exprs[plane] = result
    return core.zexpr.Expr(inputs, expr=exprs)
