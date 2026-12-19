// Copyright (C) 2026 Jonas Brehmer

"use strict";

(() => {
    // Fit consecutive groups into rows, then compare the same search turned sideways.
    // Each group uses a shared height and each photo keeps its source proportions.
    function fitRows(ratios, width, height, gap) {
        const rows = [];
        let best;

        function search(start, totalHeight, area, smallest) {
            if (start === ratios.length) {
                const availableHeight = height - gap * (rows.length - 1);
                if (availableHeight <= 0) return;
                const scale = Math.min(1, availableHeight / totalHeight);
                // Favor usable area while discouraging a single oversized photo.
                const balance = (smallest / (area / ratios.length)) ** .15;
                const score = area * scale * scale * balance;
                if (!best || score > best.score) best = {rows: rows.slice(), totalHeight, scale, score};
                return;
            }
            let sum = 0;
            let minRatio = Infinity;
            for (let end = start; end < ratios.length; end++) {
                sum += ratios[end];
                minRatio = Math.min(minRatio, ratios[end]);
                const availableWidth = width - gap * (end - start);
                if (availableWidth <= 0) break;
                const rowHeight = availableWidth / sum;
                const rowArea = rowHeight * rowHeight;
                rows.push({start, end, height: rowHeight, width: availableWidth});
                search(end + 1, totalHeight + rowHeight, area + rowArea * sum, Math.min(smallest, rowArea * minRatio));
                rows.pop();
            }
        }

        search(0, 0, 0, Infinity);
        const boxes = [];
        if (!best) return {boxes, score: 0};
        const {scale} = best;
        let y = (height - best.totalHeight * scale - gap * (best.rows.length - 1)) / 2;
        for (const row of best.rows) {
            const rowHeight = row.height * scale;
            let x = (width - row.width * scale - gap * (row.end - row.start)) / 2;
            for (let index = row.start; index <= row.end; index++) {
                const photoWidth = rowHeight * ratios[index];
                boxes.push({x, y, width: photoWidth, height: rowHeight});
                x += photoWidth + gap;
            }
            y += rowHeight + gap;
        }
        return {boxes, score: best.score};
    }

    function fitTvGrid(ratios, width, height, gap) {
        if (!ratios.length || width <= 0 || height <= 0) return [];
        const rows = fitRows(ratios, width, height, gap);
        const columns = fitRows(ratios.map(ratio => 1 / ratio), height, width, gap);
        if (rows.score >= columns.score) return rows.boxes;
        return columns.boxes.map(box => ({x: box.y, y: box.x, width: box.height, height: box.width}));
    }

    if (typeof module !== "undefined") module.exports = fitTvGrid;
    else window.fitTvGrid = fitTvGrid;
})();
