# Media Cloud interface

## Direction
A restrained, Apple-inspired Windows web utility. Its purpose is to make a long-running transfer feel clear and dependable, without claiming Apple affiliation.

## Layout
A compact navigation rail anchors the desktop workspace and becomes horizontal tabs on phones. The Activity view leads with a single live Telegram transfer panel. Spool, local copy, and video preparation sit beside it on desktop and follow it on narrow screens. Queue controls remain immediately below. Browse and Settings use the same visual vocabulary.

## Visual system
Use the platform sans stack, soft neutral page ground, white panels, and a graphite live-transfer panel with blue progress. Keep numerals tabular, corners modest, controls familiar, and shadows subtle. Dark mode follows the device preference. The generated transparent PNG at `static/media-cloud-logo.png` is the product mark and favicon; keep it raster, not SVG.

## Interaction
Keep existing control IDs and workflows. Show progress as filled horizontal tracks and text with explicit units. Preserve keyboard focus, loading, error, disabled, and empty states. Do not hide transfer safety or retry actions for visual simplicity.
