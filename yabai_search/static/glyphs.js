window.__glyphsLoaded = true;
// MOE glyph pictures: some characters in the 重編國語辭典修訂本 could not be
// written in Unicode, so the data keeps them as a picture reference like
// "&8ff0._104_0.gif;". This module swaps each reference for a
// <span class="moe-glyph"> that shows the picture, tinted with the surrounding
// text colour (the CSS mask trick, same as the IDS headword glyphs in style.css).
//
// Two shapes are handled:
//   - raw references in ordinary text (definitions, the word page), and
//   - headwords run through maskGlyphs() first: furigana() splits a headword
//     into one cell per character, which would shred "&8ff0._104_0.gif;" into
//     pieces no pattern could match. maskGlyphs replaces each reference with a
//     single private-use placeholder character so layout counts it as one
//     character, and renderGlyphs() below swaps either shape back to a picture.
//
// Loaded by index.html (before app.js, which calls maskGlyphs during rendering
// and renderGlyphs at the end of each result row) and by word.html (which calls
// renderGlyphs once on load; the word page has no app.js).

// "&<name>.gif;" / "&<name>.png;" - name is MOE's hex code, e.g. "8ff0._104_0.gif".
const MOE_GLYPH_RE = /&([A-Za-z0-9][A-Za-z0-9._-]*\.(?:gif|png));/g;

// Private-use-area characters stand in for references while text is laid out.
// The BMP private-use area (U+E000..U+F8FF) holds thousands of characters;
// this app needs one per distinct glyph (a few dozen).
const glyphNames = new Map(); // placeholder character -> reference name
const glyphChars = new Map(); // reference name -> placeholder character

// A picture glyph node for one reference. `name` comes from the regex above,
// which already forbids slashes, so it cannot escape /moe-glyphs/.
function moeGlyph(name) {
    const span = document.createElement("span");
    span.className = "moe-glyph";
    // The mask image, coloured by background-color: currentColor in the CSS.
    span.style.setProperty("--moe-glyph", `url("/moe-glyphs/${name}")`);
    // The true character is not in the data (that is the point of the picture),
    // so the reference itself is the only label to give assistive technology.
    span.setAttribute("role", "img");
    span.setAttribute("aria-label", name.replace(/\.(?:gif|png)$/, ""));
    return span;
}

// One placeholder character per distinct reference name, assigned on first use.
function placeholderFor(name) {
    let char = glyphChars.get(name);
    if (char === undefined) {
        char = String.fromCodePoint(0xe000 + glyphChars.size);
        glyphChars.set(name, char);
        glyphNames.set(char, name);
    }
    return char;
}

// Replace every glyph reference in `text` with its placeholder character.
// Call this before handing text to per-character layout (furigana); swap the
// placeholders back with renderGlyphs() once the nodes exist.
function maskMoeGlyphs(text) {
    return text.replace(MOE_GLYPH_RE, (_whole, name) => placeholderFor(name));
}

// Both kinds: MOE picture references and IDS sequences.
function maskAllGlyphs(text) {
    return maskIds(maskMoeGlyphs(text));
}



// ---------------------------------------------------------------------------------------------------------------
// IDS characters: a character that is not in Unicode (or is, but no page font has it) is written as an Ideographic
// Description Sequence, e.g. "⿰亻革" (亻 left of 革). Each sequence is shown as a picture in the colour of the text
// around it: a ready-made one (GlyphWiki / zi.tools, see idsGlyph) when there is one, otherwise composed here from a
// CJK font inside the same ink box a normal character has. The picture is a
// real <img> (a PNG data URL), so it can be right-clicked ("Copy Image") and dragged. Like the MOE references above,
// a sequence is masked to one private-use placeholder character before per-character layout (furigana) and swapped
// for its picture by renderGlyphs().

// Operators and how many parts each takes. ⿾ (mirror) and ⿿ (rotate) take one; 〾 marks a variant of one part.
const IDS_ARITY = new Map([
    ["⿰", 2], ["⿱", 2], ["⿲", 3], ["⿳", 3], ["⿴", 2], ["⿵", 2], ["⿶", 2], ["⿷", 2], ["⿸", 2], ["⿹", 2],
    ["⿺", 2], ["⿻", 2], ["⿼", 2], ["⿽", 2], ["⿾", 1], ["⿿", 1], ["〾", 1], ["㇯", 2],
]);
const IDS_START_RE = /[\u2ff0-\u2fff\u303e\u31ef]/;
// Serif (Mincho/Song), to match the ready-made GlyphWiki pictures beside them (maintainer: the style may differ
// from the page's own font).
const IDS_FONT = '"Noto Serif CJK JP", "Noto Serif CJK SC", "Noto Serif CJK TC", "Source Han Serif", ' +
    '"Hiragino Mincho ProN", "Yu Mincho", "SimSun", "Songti SC", serif';
// Left / top parts that are narrow radicals take less of the box, as in real characters.
const IDS_NARROW_LEFT = new Set([..."亻彳氵冫忄扌犭礻衤讠钅饣纟糹言金食阝卩口女木禾火石目日月王足車车耳舟虫米山巾弓歹牛子马馬骨鱼魚鸟鳥"]);
const IDS_NARROW_TOP = new Set([..."艹⺾宀穴冖竹⺮雨罒癶爫𥫗亠人入八丷"]);

const idsSequences = new Map(); // placeholder character -> sequence
const idsChars = new Map(); // sequence -> placeholder character

// Parse one sequence starting at chars[i]; returns { node, end } or null when it is not a complete sequence.
function parseIds(chars, i) {
    if (i >= chars.length) return null;
    const ch = chars[i];
    const arity = IDS_ARITY.get(ch);
    if (arity === undefined) {
        // A part: any character that is not an operator (and not a space or punctuation).
        if (/[\s.,;:!?()[\]{}"'、。，；：（）「」\/／]/.test(ch)) return null;
        return { node: { ch }, end: i + 1 };
    }
    const parts = [];
    let at = i + 1;
    for (let n = 0; n < arity; n++) {
        const part = parseIds(chars, at);
        if (!part) return null;
        parts.push(part.node);
        at = part.end;
    }
    return { node: { op: ch, parts }, end: at };
}

// Replace every complete IDS sequence in `text` with its placeholder character (U+F000 upwards, apart from the
// MOE placeholders that start at U+E000).
function maskIds(text) {
    if (!IDS_START_RE.test(text)) return text;
    const chars = [...text];
    let out = "";
    for (let i = 0; i < chars.length; ) {
        if (IDS_ARITY.has(chars[i])) {
            const parsed = parseIds(chars, i);
            if (parsed && parsed.end - i >= 2) {
                const seq = chars.slice(i, parsed.end).join("");
                let char = idsChars.get(seq);
                if (char === undefined) {
                    char = String.fromCodePoint(0xf000 + idsChars.size);
                    idsChars.set(seq, char);
                    idsSequences.set(char, seq);
                }
                out += char;
                i = parsed.end;
                continue;
            }
        }
        out += chars[i];
        i += 1;
    }
    return out;
}

// The ink box of a normal character in the gothic font, as fractions of the em square: the composed picture uses
// the same box, so it has the same margins as the text beside it.
let idsInkBox = null;
function inkBox(ctx, size) {
    if (idsInkBox) return idsInkBox;
    ctx.font = `400 ${size}px ${IDS_FONT}`;
    const m = ctx.measureText("国");
    // A CJK character's em square runs from 0.88 em above the baseline to 0.12 em below it (the img is placed the
    // same way in style.css). The font's own ascent (1.16 em in Noto Sans CJK) is the line's, not the square's.
    const ascent = size * 0.88;
    const left = Math.max(0, -m.actualBoundingBoxLeft) / size;
    const right = m.actualBoundingBoxRight / size;
    const top = (ascent - m.actualBoundingBoxAscent) / size;
    const bottom = (ascent + m.actualBoundingBoxDescent) / size;
    idsInkBox = right > left && bottom > top ? { left, right, top, bottom, ascent: ascent / size }
        : { left: 0.06, right: 0.94, top: 0.06, bottom: 0.94, ascent: 0.88 };
    return idsInkBox;
}

// The ink size of a part drawn at `size`: a character's measured ink, a sequence's natural box.
function idsNatural(ctx, node, size) {
    if (node.ch) {
        ctx.font = `400 ${size}px ${IDS_FONT}`;
        const m = ctx.measureText(node.ch);
        const w = m.actualBoundingBoxLeft + m.actualBoundingBoxRight;
        const h = m.actualBoundingBoxAscent + m.actualBoundingBoxDescent;
        return { w: w > 0 ? w : size * 0.9, h: h > 0 ? h : size * 0.9 };
    }
    return { w: size * 0.9, h: size * 0.9 };
}

// Radicals and crowns are made to be squeezed into one side of a character, so they may change shape more.
function idsStretchLimit(node) {
    return node.ch && (IDS_NARROW_LEFT.has(node.ch) || IDS_NARROW_TOP.has(node.ch)) ? 2.4 : 1.6;
}

// Draw one part (a character, or a nested sequence) in the box (x, y, w, h). A character keeps close to its own
// shape: its width and height scales differ by at most idsStretchLimit, and what is left of the box is shared
// evenly around it, so nothing looks stretched; strokes get a heavier weight as the part gets smaller.
function drawIdsNode(ctx, node, x, y, w, h, size, color) {
    if (node.ch) {
        if (w < 1 || h < 1) return;
        ctx.save();
        ctx.font = `400 ${size}px ${IDS_FONT}`;
        let m = ctx.measureText(node.ch);
        let inkW = m.actualBoundingBoxLeft + m.actualBoundingBoxRight;
        let inkH = m.actualBoundingBoxAscent + m.actualBoundingBoxDescent;
        if (inkW > 0 && inkH > 0) {
            const limit = idsStretchLimit(node);
            let sx = w / inkW;
            let sy = h / inkH;
            if (sx > sy * limit) sx = sy * limit;
            if (sy > sx * limit) sy = sx * limit;
            // The direction squeezed most (its strokes come out thinnest) decides how much heavier they are drawn.
            const scale = Math.min(sx, sy);
            // Noto Sans CJK's stroke grows about 1.2x at 500, 1.55x at 700 and 1.9x at 900: aim for about 0.85
            // of the normal stroke after shrinking, a little lighter than the text around it, as in real characters.
            const weight = scale < 0.5 ? 600 : scale < 0.7 ? 500 : 400;
            if (weight !== 400) {
                ctx.font = `${weight} ${size}px ${IDS_FONT}`;
                m = ctx.measureText(node.ch);
                inkW = m.actualBoundingBoxLeft + m.actualBoundingBoxRight;
                inkH = m.actualBoundingBoxAscent + m.actualBoundingBoxDescent;
                sx = Math.min(sx, w / inkW);
                sy = Math.min(sy, h / inkH);
            }
            const drawW = inkW * sx;
            const drawH = inkH * sy;
            ctx.translate(x + (w - drawW) / 2, y + (h - drawH) / 2);
            ctx.scale(sx, sy);
            ctx.fillStyle = color;
            ctx.textBaseline = "alphabetic";
            ctx.fillText(node.ch, m.actualBoundingBoxLeft, m.actualBoundingBoxAscent);
        }
        ctx.restore();
        return;
    }
    const [a, b, c] = node.parts;
    const gap = size * 0.035;
    // The share of the first part along one axis: fixed for radicals and crowns, otherwise from the parts' own
    // widths (or heights), kept between 30% and 70%.
    const share = (fixed, first, second, along) => {
        if (fixed) return fixed;
        const p = idsNatural(ctx, first, size)[along];
        const q = idsNatural(ctx, second, size)[along];
        return Math.min(0.7, Math.max(0.3, p / (p + q)));
    };
    switch (node.op) {
        case "⿰": {
            const r = share(a.ch && IDS_NARROW_LEFT.has(a.ch) ? 0.4 : 0, a, b, "w");
            drawIdsNode(ctx, a, x, y, w * r - gap / 2, h, size, color);
            drawIdsNode(ctx, b, x + w * r + gap / 2, y, w * (1 - r) - gap / 2, h, size, color);
            break;
        }
        case "⿱": {
            const r = share(a.ch && IDS_NARROW_TOP.has(a.ch) ? 0.33 : 0, a, b, "h");
            drawIdsNode(ctx, a, x, y, w, h * r - gap / 2, size, color);
            drawIdsNode(ctx, b, x, y + h * r + gap / 2, w, h * (1 - r) - gap / 2, size, color);
            break;
        }
        case "⿲":
            [a, b, c].forEach((part, i) => drawIdsNode(ctx, part, x + (w / 3) * i + gap / 2, y, w / 3 - gap, h, size, color));
            break;
        case "⿳":
            [a, b, c].forEach((part, i) => drawIdsNode(ctx, part, x, y + (h / 3) * i + gap / 2, w, h / 3 - gap, size, color));
            break;
        case "⿾": // mirrored left to right
            ctx.save();
            ctx.translate(x + w, y);
            ctx.scale(-1, 1);
            drawIdsNode(ctx, a, 0, 0, w, h, size, color);
            ctx.restore();
            break;
        case "⿿": // turned upside down
            ctx.save();
            ctx.translate(x + w, y + h);
            ctx.scale(-1, -1);
            drawIdsNode(ctx, a, 0, 0, w, h, size, color);
            ctx.restore();
            break;
        case "〾": // a variant of the part: the part itself is the closest picture
            drawIdsNode(ctx, a, x, y, w, h, size, color);
            break;
        default: {
            // Surrounds and overlays: the first part fills the box, the second sits where the first leaves room
            // (fractions of the box: left, top, right, bottom).
            const inner = {
                "⿴": [0.25, 0.25, 0.75, 0.75], "⿵": [0.22, 0.32, 0.78, 0.94], "⿶": [0.22, 0.06, 0.78, 0.68],
                "⿷": [0.32, 0.22, 0.94, 0.78], "⿸": [0.34, 0.34, 1, 1], "⿹": [0, 0.34, 0.66, 1],
                "⿺": [0.3, 0, 1, 0.7], "⿼": [0.06, 0.22, 0.68, 0.78], "⿽": [0, 0, 0.7, 0.7],
                "⿻": [0, 0, 1, 1], "㇯": [0, 0, 1, 1],
            }[node.op] || [0.25, 0.25, 0.75, 0.75];
            drawIdsNode(ctx, a, x, y, w, h, size, color);
            drawIdsNode(ctx, b, x + w * inner[0], y + h * inner[1], w * (inner[2] - inner[0]), h * (inner[3] - inner[1]), size, color);
        }
    }
}

// --- Pictures -------------------------------------------------------------------------------------------------
// Every picture is made in two steps. First a SOURCE: a px x px canvas whose alpha is the ink, from a ready-made
// picture (GlyphWiki / zi.tools SVG, hand-picked Commons PNG) or, without one, composed from a font. Then
// finishPicture() cuts the ink out of the source (whatever margins the source had) and places it in the ink box that a
// real character of the page's own font has at that size, in the text colour. So a picture always has the size,
// margins and position of the characters next to it.

const IDS_GLYPH_DIR = "/static/ids-glyphs/";
let idsMapPromise = null;
function idsMap() {
    if (!idsMapPromise) {
        idsMapPromise = fetch(IDS_GLYPH_DIR + "map.json").then((r) => (r.ok ? r.json() : {})).catch(() => ({}));
    }
    return idsMapPromise;
}

function loadImage(src) {
    return new Promise((resolve) => {
        const image = new Image();
        image.onload = () => resolve(image);
        image.onerror = () => resolve(null);
        image.src = src;
    });
}

// The source canvas of one ready-made picture (cached per file and size), or null.
const idsSourceCache = new Map();
function readySource(file, px) {
    const key = `${file}|${px}`;
    if (!idsSourceCache.has(key)) {
        idsSourceCache.set(key, (async () => {
            const canvas = document.createElement("canvas");
            canvas.width = px;
            canvas.height = px;
            const ctx = canvas.getContext("2d");
            if (file.endsWith(".svg")) {
                const svg = await fetch(IDS_GLYPH_DIR + file).then((r) => (r.ok ? r.text() : "")).catch(() => "");
                if (!svg) return null;
                const image = await loadImage("data:image/svg+xml;charset=utf-8," +
                    encodeURIComponent(svg.replace(/fill="[^"]*"/g, 'fill="black"')));
                if (!image) return null;
                ctx.drawImage(image, 0, 0, px, px);
                return canvas;
            }
            // A Commons PNG: black ink on white, black ink on transparency, or WHITE ink on transparency. With any
            // transparency the alpha is the ink; a fully opaque picture's ink is its darkness.
            const image = await loadImage(IDS_GLYPH_DIR + file);
            if (!image) return null;
            const scale = Math.min(px / image.naturalWidth, px / image.naturalHeight);
            ctx.drawImage(image, (px - image.naturalWidth * scale) / 2, (px - image.naturalHeight * scale) / 2,
                image.naturalWidth * scale, image.naturalHeight * scale);
            const data = ctx.getImageData(0, 0, px, px);
            const d = data.data;
            let transparent = false;
            for (let k = 3; k < d.length; k += 4) {
                if (d[k] < 250) {
                    transparent = true;
                    break;
                }
            }
            // Only the inside of the drawn picture counts as opaque; the margins around a non-square one are empty.
            const x0 = Math.ceil((px - image.naturalWidth * scale) / 2);
            const y0 = Math.ceil((px - image.naturalHeight * scale) / 2);
            const opaque = !transparent || (() => {
                for (let y = y0; y < px - y0; y += 4) {
                    for (let x = x0; x < px - x0; x += 4) if (d[(y * px + x) * 4 + 3] < 250) return false;
                }
                return true;
            })();
            for (let k = 0; k < d.length; k += 4) {
                // Opaque: dark is ink; near-white greys (scan noise, a faint frame) are not.
                const lum = d[k] * 0.299 + d[k + 1] * 0.587 + d[k + 2] * 0.114;
                // (times the alpha: the empty margins around a non-square picture are transparent black, not ink)
                const ink = opaque ? Math.max(0, Math.min(255, (210 - lum) * 255 / 170)) * (d[k + 3] / 255) : d[k + 3];
                d[k] = d[k + 1] = d[k + 2] = 0;
                d[k + 3] = ink;
            }
            ctx.putImageData(data, 0, 0);
            return canvas;
        })());
    }
    return idsSourceCache.get(key);
}

// The source canvas of a sequence with no ready-made picture: composed from a font (drawIdsNode).
function composedSource(seq, px) {
    const canvas = document.createElement("canvas");
    canvas.width = px;
    canvas.height = px;
    const ctx = canvas.getContext("2d");
    const parsed = parseIds([...seq], 0);
    if (parsed) drawIdsNode(ctx, parsed.node, 0, 0, px, px, px, "black");
    return canvas;
}

// Where a real character's ink sits in its em square for the page's font (fractions of the em), and how far the
// square reaches below the baseline. Measured once per font with 国.
const idsFontBoxes = new Map();
function fontInkBox(family) {
    if (idsFontBoxes.has(family)) return idsFontBoxes.get(family);
    const size = 200;
    const ctx = document.createElement("canvas").getContext("2d");
    ctx.font = `400 ${size}px ${family}`;
    const m = ctx.measureText("国");
    // The em square's bottom is the ideographic baseline; 0.12 em below the alphabetic one when the browser does
    // not report it.
    let descent = typeof m.ideographicBaseline === "number" ? -m.ideographicBaseline / size : 0.12;
    if (!(descent > 0 && descent < 0.3)) descent = 0.12;
    const emTop = (1 - descent) * size; // the alphabetic baseline, measured from the square's top
    const box = {
        descent,
        left: Math.max(0, -m.actualBoundingBoxLeft) / size,
        right: m.actualBoundingBoxRight / size,
        top: (emTop - m.actualBoundingBoxAscent) / size,
        bottom: (emTop + m.actualBoundingBoxDescent) / size,
    };
    if (!(box.right > box.left + 0.5 && box.bottom > box.top + 0.5)) {
        Object.assign(box, { left: 0.05, right: 0.95, top: 0.06, bottom: 0.94 });
    }
    idsFontBoxes.set(family, box);
    return box;
}

// Cut the ink out of `source` and fit it (proportions kept, centred) into the page font's ink box, in `color`.
function finishPicture(source, color, px, box) {
    const sctx = source.getContext("2d");
    const d = sctx.getImageData(0, 0, source.width, source.height).data;
    let minX = source.width, minY = source.height, maxX = -1, maxY = -1;
    for (let y = 0; y < source.height; y++) {
        for (let x = 0; x < source.width; x++) {
            if (d[(y * source.width + x) * 4 + 3] > 80) {
                if (x < minX) minX = x;
                if (x > maxX) maxX = x;
                if (y < minY) minY = y;
                if (y > maxY) maxY = y;
            }
        }
    }
    const canvas = document.createElement("canvas");
    canvas.width = px;
    canvas.height = px;
    if (maxX < 0) return canvas.toDataURL("image/png");
    const inkW = maxX - minX + 1;
    const inkH = maxY - minY + 1;
    const boxW = (box.right - box.left) * px;
    const boxH = (box.bottom - box.top) * px;
    // Proportions kept, except that a picture may be stretched up to 1.25 times in one direction to fill more of
    // the box (composed pictures are often a little flat or narrow).
    const scale = Math.min(boxW / inkW, boxH / inkH);
    const w = Math.min(boxW, inkW * scale * (boxW / inkW > scale ? 1.25 : 1));
    const h = Math.min(boxH, inkH * scale * (boxH / inkH > scale ? 1.25 : 1));
    const ctx = canvas.getContext("2d");
    ctx.drawImage(source, minX, minY, inkW, inkH, box.left * px + (boxW - w) / 2, box.top * px + (boxH - h) / 2, w, h);
    // Colour the ink: keep its alpha, replace its colour.
    ctx.globalCompositeOperation = "source-in";
    ctx.fillStyle = color;
    ctx.fillRect(0, 0, px, px);
    return canvas.toDataURL("image/png");
}

// Every picture in the page, so a theme switch can repaint them.
const idsLiveImages = new Set();

// An <img> for one sequence: an ordinary image, so right-click "Copy Image" and drag both work. Its text (alt) is
// the Unicode character when there is one. It is painted once it is in the page, and painted again whenever the text
// colour around it changes (a colour transition, a theme switch).
function idsGlyph(seq) {
    const img = document.createElement("img");
    img.className = "ids-char";
    img.alt = seq;
    img.title = seq;
    img.draggable = true;
    // Until it is painted, a transparent pixel keeps the layout steady.
    img.src = "data:image/gif;base64,R0lGODlhAQABAAAAACH5BAEKAAEALAAAAAABAAEAAAICTAEAOw==";
    let painted = "";
    const paint = async () => {
        const style = getComputedStyle(img.parentElement || img);
        const size = parseFloat(style.fontSize) || 16;
        const px = Math.max(48, Math.round(size * Math.max(2, window.devicePixelRatio || 1)));
        const key = `${style.color}|${style.fontFamily}|${px}`;
        if (key === painted) return;
        painted = key;
        const box = fontInkBox(style.fontFamily);
        img.style.verticalAlign = `${-box.descent}em`;
        const ready = (await idsMap())[seq];
        let source = null;
        if (ready) {
            if (ready.char) {
                img.alt = ready.char;
                img.title = `${ready.char} (${seq})`;
            }
            source = await readySource(ready.file, px);
        }
        img.src = finishPicture(source || composedSource(seq, px), style.color, px, box);
    };
    const start = (tries) => {
        if (!img.isConnected) {
            // A timer, not requestAnimationFrame: that one does not run while the tab is in the background.
            if (tries < 100) setTimeout(() => start(tries + 1), 30);
            return;
        }
        idsLiveImages.add(img);
        img.__idsRepaint = paint;
        paint();
        // The row may still be fading to its final colour: look again once transitions are over.
        setTimeout(paint, 400);
        setTimeout(paint, 1500);
    };
    setTimeout(() => start(0), 0);
    return img;
}

// A theme switch changes the text colour of every picture.
new MutationObserver(() => {
    for (const img of idsLiveImages) {
        if (!img.isConnected) idsLiveImages.delete(img);
        else setTimeout(img.__idsRepaint, 250);
    }
}).observe(document.documentElement, { attributes: true, attributeFilter: ["class", "style"] });

// Replace glyph references and placeholders inside `root`'s text nodes with
// picture spans. Safe to call more than once: the spans hold no text nodes of
// their own, so later passes find nothing new. Each text node is split around
// the matches and the pieces keep their original parent, so no layout or
// tone-colouring class around the node is disturbed.
function renderGlyphs(root) {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const targets = [];
    let node;
    while ((node = walker.nextNode())) {
        const data = node.data;
        MOE_GLYPH_RE.lastIndex = 0;
        if (
            MOE_GLYPH_RE.test(data) ||
            IDS_START_RE.test(data) ||
            [...data].some((ch) => glyphNames.has(ch) || idsSequences.has(ch))
        ) {
            targets.push(node);
        }
    }
    for (const text of targets) {
        // Mask first, then split on placeholders - one pass handles both shapes.
        const masked = maskIds(maskMoeGlyphs(text.data));
        const fragment = document.createDocumentFragment();
        let buffer = "";
        for (const ch of masked) {
            const seq = idsSequences.get(ch);
            if (seq !== undefined) {
                if (buffer) {
                    fragment.append(buffer);
                    buffer = "";
                }
                fragment.append(idsGlyph(seq));
                continue;
            }
            const name = glyphNames.get(ch);
            if (name === undefined) {
                buffer += ch;
                continue;
            }
            if (buffer) {
                fragment.append(buffer);
                buffer = "";
            }
            fragment.append(moeGlyph(name));
        }
        if (buffer) fragment.append(buffer);
        text.replaceWith(fragment);
    }
}

// The word page renders once on load, so swap its references right away.
if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => {
        const main = document.querySelector(".word-main");
        if (main) renderGlyphs(main);
    });
} else {
    const main = document.querySelector(".word-main");
    if (main) renderGlyphs(main);
}

window.renderGlyphs = renderGlyphs;
window.maskAllGlyphs = maskAllGlyphs;
window.maskIds = maskIds;
// For debugging in the browser console.
window.__ids = { idsMap, readySource, composedSource, finishPicture, fontInkBox, idsGlyph };
