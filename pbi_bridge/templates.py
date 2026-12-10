"""Starter code for scaffold_custom_visual. Every template follows the same animation rules:
- animate transform / opacity (or SVG attributes), never CSS layout properties
- 300-800 ms, ease-out
- animate only when the data changed (not on formatting-only or resize updates)
- no animation when Windows 'reduce animations' is on (prefers-reduced-motion)
- any frame loop stops as soon as nothing is moving
"""

COMMON_TS = """const reduceMotion = (): boolean =>
    typeof window !== "undefined" && !!window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

/** Short fingerprint of the data, to tell data changes from formatting/resize updates. */
const dataKey = (labels: string[], values: number[]): string => labels.join("|") + "#" + values.join(",");
"""

VISUAL_TS = {
    "basic": """import powerbi from "powerbi-visuals-api";
import "./../style/visual.less";
import IVisual = powerbi.extensibility.visual.IVisual;
import VisualConstructorOptions = powerbi.extensibility.visual.VisualConstructorOptions;
import VisualUpdateOptions = powerbi.extensibility.visual.VisualUpdateOptions;

""" + COMMON_TS + """
export class Visual implements IVisual {
    private root: HTMLElement;
    private lastKey = "";
    constructor(options: VisualConstructorOptions) {
        this.root = document.createElement("div");
        this.root.className = "root";
        options.element.appendChild(this.root);
    }
    public update(options: VisualUpdateOptions) {
        const cat = options.dataViews?.[0]?.categorical;
        const labels = (cat?.categories?.[0]?.values ?? []).map(String);
        const values = (cat?.values?.[0]?.values ?? []).map(v => Number(v) || 0);
        const key = dataKey(labels, values);
        const animate = key !== this.lastKey && !reduceMotion();
        this.lastKey = key;
        const max = Math.max(1, ...values);
        this.root.replaceChildren(...labels.map((l, i) => {
            const row = document.createElement("div"); row.className = "row";
            const name = document.createElement("span"); name.textContent = l;
            const track = document.createElement("div"); track.className = "track";
            const bar = document.createElement("div"); bar.className = "bar";
            const target = `scaleX(${values[i] / max})`;
            // grow with transform (GPU), not width (layout)
            bar.style.transform = animate ? "scaleX(0)" : target;
            track.appendChild(bar); row.append(name, track);
            if (animate) requestAnimationFrame(() => { bar.style.transform = target; });
            return row;
        }));
    }
}
""",
    "d3": """import powerbi from "powerbi-visuals-api";
import * as d3 from "d3";
import "./../style/visual.less";
import IVisual = powerbi.extensibility.visual.IVisual;
import VisualConstructorOptions = powerbi.extensibility.visual.VisualConstructorOptions;
import VisualUpdateOptions = powerbi.extensibility.visual.VisualUpdateOptions;

""" + COMMON_TS + """
export class Visual implements IVisual {
    private svg: d3.Selection<SVGSVGElement, unknown, null, undefined>;
    private lastKey = "";
    constructor(options: VisualConstructorOptions) {
        this.svg = d3.select(options.element).append("svg");
    }
    public update(options: VisualUpdateOptions) {
        const { width, height } = options.viewport;
        this.svg.attr("width", width).attr("height", height);
        const cat = options.dataViews?.[0]?.categorical;
        const labels = (cat?.categories?.[0]?.values ?? []).map(String);
        const values = (cat?.values?.[0]?.values ?? []).map(v => Number(v) || 0);
        const key = dataKey(labels, values);
        const duration = key !== this.lastKey && !reduceMotion() ? 600 : 0;   // resize / formatting: no replay
        this.lastKey = key;
        const x = d3.scaleBand().domain(labels).range([30, width - 10]).padding(0.25);
        const y = d3.scaleLinear().domain([0, d3.max(values) || 1]).nice().range([height - 24, 10]);
        this.svg.selectAll<SVGRectElement, number>("rect").data(values).join(
            enter => enter.append("rect").attr("y", height - 24).attr("height", 0).attr("fill", "#0A66C2"),
            upd => upd, exit => exit.remove())
            .attr("x", (_, i) => x(labels[i]) ?? 0).attr("width", x.bandwidth())
            .transition().duration(duration).ease(d3.easeCubicOut)
            .attr("y", v => y(v)).attr("height", v => height - 24 - y(v));
    }
}
""",
    "three": """import powerbi from "powerbi-visuals-api";
import * as THREE from "three";
import "./../style/visual.less";
import IVisual = powerbi.extensibility.visual.IVisual;
import VisualConstructorOptions = powerbi.extensibility.visual.VisualConstructorOptions;
import VisualUpdateOptions = powerbi.extensibility.visual.VisualUpdateOptions;

""" + COMMON_TS + """
const DURATION = 700;
const easeOut = (t: number) => 1 - Math.pow(1 - t, 3);

export class Visual implements IVisual {
    private renderer: THREE.WebGLRenderer;
    private scene = new THREE.Scene();
    private camera = new THREE.PerspectiveCamera(40, 1, 0.1, 100);
    private bars: { mesh: THREE.Mesh; target: number }[] = [];
    private lastKey = "";
    private raf = 0;
    private tweenStart = 0;

    constructor(options: VisualConstructorOptions) {
        this.renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
        this.renderer.setPixelRatio(Math.min(2, window.devicePixelRatio || 1));   // sharp but not wasteful
        options.element.appendChild(this.renderer.domElement);
        this.scene.add(new THREE.AmbientLight(0xffffff, 0.7));
        const sun = new THREE.DirectionalLight(0xffffff, 0.9); sun.position.set(3, 6, 4); this.scene.add(sun);
        this.camera.position.set(0, 4, 9); this.camera.lookAt(0, 0.8, 0);
    }

    /** Draw one frame; keep looping only while the tween is running. */
    private frame = (now: number) => {
        const t = Math.min(1, (now - this.tweenStart) / DURATION);
        const k = easeOut(t);
        for (const b of this.bars) {
            const h = Math.max(0.001, b.target * k);
            b.mesh.scale.y = h; b.mesh.position.y = h / 2;
        }
        this.renderer.render(this.scene, this.camera);
        this.raf = t < 1 ? requestAnimationFrame(this.frame) : 0;   // stops by itself: idle CPU afterwards
    };

    private play(animate: boolean) {
        cancelAnimationFrame(this.raf);
        this.tweenStart = animate ? performance.now() : performance.now() - DURATION;
        this.raf = requestAnimationFrame(this.frame);
    }

    public update(options: VisualUpdateOptions) {
        const { width, height } = options.viewport;
        this.renderer.setSize(width, height);
        this.camera.aspect = width / Math.max(1, height); this.camera.updateProjectionMatrix();
        const cat = options.dataViews?.[0]?.categorical;
        const labels = (cat?.categories?.[0]?.values ?? []).map(String);
        const values = (cat?.values?.[0]?.values ?? []).map(v => Number(v) || 0);
        const key = dataKey(labels, values);
        const changed = key !== this.lastKey;
        this.lastKey = key;
        if (changed) {
            const max = Math.max(1, ...values);
            this.bars.forEach(b => { this.scene.remove(b.mesh); b.mesh.geometry.dispose(); });
            this.bars = values.map((v, i) => {
                const mesh = new THREE.Mesh(new THREE.BoxGeometry(0.6, 1, 0.6), new THREE.MeshStandardMaterial({ color: 0x0a66c2 }));
                mesh.position.x = (i - (values.length - 1) / 2) * 0.9;
                this.scene.add(mesh);
                return { mesh, target: (v / max) * 3 + 0.05 };
            });
        }
        this.play(changed && !reduceMotion());   // resize/formatting: one still frame, no replay
    }

    public destroy() { cancelAnimationFrame(this.raf); this.renderer.dispose(); }
}
""",
}

STYLE_LESS = """.root { font: 12px 'Segoe UI'; padding: 6px; }
.row { display: flex; gap: 6px; align-items: center; margin: 3px 0; }
.row span { width: 30%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.track { flex: 1; height: 12px; }
.bar { height: 100%; background: #0A66C2; border-radius: 3px; transform-origin: left center;
       transition: transform .6s cubic-bezier(.22, .61, .36, 1); will-change: transform; }
@media (prefers-reduced-motion: reduce) { .bar { transition: none; } }
"""
