"""The Studio's 3D-figure route for Qwen-Image 2.1 scene shots.

Studio puts the cast into a real location photo. This route stands each
person at the right size and place by building a simple 3D figure of them in
the room's own camera, draws Qwen-Image 2.1 over those figures with their
depth as a guide, gives each person their own face with Qwen-Image 2.1's face
edit, and adds the location's own fine texture. Nothing in the chain is
written by a language model and nothing is done by hand (the research
notebook's ideas 117 to 282).

- ``extra``: the optional packages the body model needs, installed on demand.
- ``room``: reading the location once (horizon, focal, camera height, floor).
- ``figures``: the Anny body figures and the depth guide.
- ``light``: the light sentence, from measurements of the photo.
- ``prompt``: the prompt, built by fixed code.
- ``graphs``: the render and face edit graphs, from the built-in workflows.
- ``swap``: finding each face in the render, cropping and pasting back.
- ``grain``: the location's own fine texture.
- ``shoot``: the job that runs the chain.
"""
