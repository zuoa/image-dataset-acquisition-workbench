PHOTO_ROTATION_ANGLES = (0, 90, 180, 270)


def rotated_size(width, height, degrees):
    return (height, width) if degrees in (90, 270) else (width, height)


def rotate_regions(regions, width, height, degrees):
    """Map half-open crop rectangles through a clockwise rotation."""
    if not degrees:
        return [dict(region) for region in regions]
    rotated = []
    for region in regions:
        x, y, w, h = (region[key] for key in ("x", "y", "w", "h"))
        if degrees == 90:
            x, y, w, h = height - y - h, x, h, w
        elif degrees == 180:
            x, y = width - x - w, height - y - h
        elif degrees == 270:
            x, y, w, h = y, width - x - w, h, w
        rotated.append(dict(region, x=x, y=y, w=w, h=h))
    return rotated
