import { useEffect, useRef, useState } from "react";
import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";

/**
 * The taste map as a starry cube. Every title is a star placed by its tag embedding
 * (PCA to 3 axes on the backend). Your titles glow in their pocket's colour, picks are
 * linked to the title that explains them by faint constellation lines, and tapping any
 * star asks for picks around it.
 */

const STAR_VERTEX = `
attribute float aSize;
attribute vec3 aColor;
attribute float aPhase;
uniform float uTime;
uniform float uScale;
uniform float uTwinkle;
varying vec3 vColor;
void main() {
  vec4 mv = modelViewMatrix * vec4(position, 1.0);
  float tw = 1.0 + uTwinkle * 0.22 * sin(uTime * 1.6 + aPhase);
  gl_PointSize = aSize * tw * uScale * (4.5 / -mv.z);
  gl_Position = projectionMatrix * mv;
  vColor = aColor * (0.85 + 0.15 * tw);
}`;

const STAR_FRAGMENT = `
varying vec3 vColor;
void main() {
  float d = length(gl_PointCoord - 0.5) * 2.0;
  if (d > 1.0) discard;
  float a = exp(-d * d * 14.0) + 0.55 * exp(-d * d * 4.0);
  gl_FragColor = vec4(vColor, a);
}`;

const RING_VERTEX = `
uniform float uScale;
void main() {
  vec4 mv = modelViewMatrix * vec4(position, 1.0);
  gl_PointSize = 44.0 * uScale * (4.5 / -mv.z);
  gl_Position = projectionMatrix * mv;
}`;

const RING_FRAGMENT = `
uniform float uTime;
void main() {
  float d = length(gl_PointCoord - 0.5) * 2.0;
  float ring = smoothstep(0.09, 0.0, abs(d - 0.8));
  gl_FragColor = vec4(vec3(1.0), ring * (0.55 + 0.35 * sin(uTime * 2.4)));
}`;

const HALF = 1.08; // cube half-size; stars live in [-1, 1]
const AXIS_POS = [
  [1, 0, 0],
  [0, 1, 0],
  [0, 0, 1],
];
const WHITE = new THREE.Color(1, 1, 1);

function hashPhase(key) {
  let h = 0;
  for (let i = 0; i < key.length; i++) h = (h * 31 + key.charCodeAt(i)) | 0;
  return (Math.abs(h) % 628) / 100;
}

export default function TasteSpace({ points, results, seedKey, activePocket, axes, colors, onPick }) {
  const mountRef = useRef(null);
  const tipRef = useRef(null);
  const labelRefs = useRef([]);
  const sceneRef = useRef(null);
  const onPickRef = useRef(onPick);
  const [failed, setFailed] = useState(false);
  onPickRef.current = onPick;

  // Scene, camera, controls and the render loop: set up once.
  useEffect(() => {
    const mount = mountRef.current;
    let renderer;
    try {
      renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
    } catch {
      setFailed(true);
      return undefined;
    }
    const reduceMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    renderer.domElement.style.display = "block";
    renderer.domElement.style.touchAction = "none";
    mount.appendChild(renderer.domElement);

    const scene = new THREE.Scene();
    const camera = new THREE.PerspectiveCamera(42, 1, 0.1, 100);
    camera.position.set(2.7, 1.5, 3.3);
    const controls = new OrbitControls(camera, renderer.domElement);
    controls.enableDamping = true;
    controls.dampingFactor = 0.08;
    controls.enablePan = false;
    controls.minDistance = 2.2;
    controls.maxDistance = 8;
    controls.rotateSpeed = 0.6;
    controls.autoRotate = !reduceMotion;
    controls.autoRotateSpeed = 0.45;
    let touched = false;
    controls.addEventListener("start", () => {
      touched = true;
      controls.autoRotate = false;
    });

    const cube = new THREE.LineSegments(
      new THREE.EdgesGeometry(new THREE.BoxGeometry(HALF * 2, HALF * 2, HALF * 2)),
      new THREE.LineBasicMaterial({ color: 0x8b9bb4, transparent: true, opacity: 0.16 })
    );
    scene.add(cube);

    // Faint background dust for depth.
    const dustPos = new Float32Array(500 * 3);
    for (let i = 0; i < 500; i++) {
      const v = new THREE.Vector3().randomDirection().multiplyScalar(3 + Math.random() * 5);
      dustPos.set([v.x, v.y, v.z], i * 3);
    }
    const dustGeo = new THREE.BufferGeometry();
    dustGeo.setAttribute("position", new THREE.BufferAttribute(dustPos, 3));
    const dust = new THREE.Points(
      dustGeo,
      new THREE.PointsMaterial({ color: 0xffffff, size: 0.018, transparent: true, opacity: 0.35, depthWrite: false })
    );
    scene.add(dust);

    const uniforms = { uTime: { value: 0 }, uScale: { value: renderer.getPixelRatio() }, uTwinkle: { value: reduceMotion ? 0 : 1 } };
    const stars = new THREE.Points(
      new THREE.BufferGeometry(),
      new THREE.ShaderMaterial({
        uniforms,
        vertexShader: STAR_VERTEX,
        fragmentShader: STAR_FRAGMENT,
        transparent: true,
        depthWrite: false,
        blending: THREE.AdditiveBlending,
      })
    );
    scene.add(stars);

    const lines = new THREE.LineSegments(
      new THREE.BufferGeometry(),
      new THREE.LineBasicMaterial({ vertexColors: true, transparent: true, opacity: 0, depthWrite: false, blending: THREE.AdditiveBlending })
    );
    scene.add(lines);

    const ringGeo = new THREE.BufferGeometry();
    ringGeo.setAttribute("position", new THREE.BufferAttribute(new Float32Array(3), 3));
    const ring = new THREE.Points(
      ringGeo,
      new THREE.ShaderMaterial({ uniforms, vertexShader: RING_VERTEX, fragmentShader: RING_FRAGMENT, transparent: true, depthWrite: false })
    );
    ring.visible = false;
    scene.add(ring);

    const state = { renderer, camera, stars, lines, ring, list: [], hovered: null, linesTarget: 0 };
    sceneRef.current = state;

    let width = 1;
    let height = 1;
    const resize = () => {
      width = mount.clientWidth || 1;
      height = mount.clientHeight || 1;
      renderer.setSize(width, height);
      camera.aspect = width / height;
      if (!touched) camera.position.setLength(camera.aspect < 0.9 ? 6 : 4.6);
      camera.updateProjectionMatrix();
    };
    const observer = new ResizeObserver(resize);
    observer.observe(mount);
    resize();

    const v = new THREE.Vector3();
    const toScreen = (pos) => {
      v.copy(pos).project(camera);
      return { x: ((v.x + 1) / 2) * width, y: ((1 - v.y) / 2) * height, behind: v.z > 1 };
    };

    const nearest = (event) => {
      const rect = renderer.domElement.getBoundingClientRect();
      const x = event.clientX - rect.left;
      const y = event.clientY - rect.top;
      let best = null;
      let bestScore = 16 * 16;
      for (const s of state.list) {
        const p = toScreen(s.pos);
        if (p.behind) continue;
        const d = ((p.x - x) ** 2 + (p.y - y) ** 2) / (s.big ? 2 : 1);
        if (d < bestScore) {
          bestScore = d;
          best = s;
        }
      }
      return best;
    };

    const tip = tipRef.current;
    const showTip = (s) => {
      state.hovered = s;
      renderer.domElement.style.cursor = s ? "pointer" : "grab";
      if (!tip) return;
      if (!s) {
        tip.style.opacity = "0";
        return;
      }
      tip.textContent = s.point.year ? `${s.point.title} · ${s.point.year}` : s.point.title;
      tip.style.opacity = "1";
    };

    let downAt = null;
    const onMove = (e) => {
      if (e.pointerType === "mouse" || !downAt) showTip(nearest(e));
    };
    const onDown = (e) => {
      downAt = { x: e.clientX, y: e.clientY };
    };
    const onUp = (e) => {
      if (downAt && Math.hypot(e.clientX - downAt.x, e.clientY - downAt.y) < 6) {
        const s = nearest(e);
        if (s) onPickRef.current?.(s.point);
      }
      downAt = null;
    };
    const onLeave = () => showTip(null);
    const el = renderer.domElement;
    el.addEventListener("pointermove", onMove);
    el.addEventListener("pointerdown", onDown);
    el.addEventListener("pointerup", onUp);
    el.addEventListener("pointerleave", onLeave);

    const clock = new THREE.Clock();
    let frame;
    const loop = () => {
      frame = requestAnimationFrame(loop);
      uniforms.uTime.value = clock.getElapsedTime();
      const mat = lines.material;
      mat.opacity += (state.linesTarget - mat.opacity) * 0.06;
      controls.update();
      renderer.render(scene, camera);
      labelRefs.current.forEach((label, i) => {
        if (!label) return;
        const axis = Math.floor(i / 2);
        const sign = i % 2 === 0 ? 1 : -1;
        const [ax, ay, az] = AXIS_POS[axis];
        const p = toScreen(new THREE.Vector3(ax * sign * 1.22, ay * sign * 1.22, az * sign * 1.22));
        label.style.opacity = p.behind ? "0" : "1";
        label.style.transform = `translate(${p.x}px, ${p.y}px) translate(-50%, -50%)`;
      });
      if (state.hovered && tip) {
        const p = toScreen(state.hovered.pos);
        tip.style.transform = `translate(${p.x}px, ${p.y - 18}px) translate(-50%, -100%)`;
      }
    };
    loop();

    return () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
      el.removeEventListener("pointermove", onMove);
      el.removeEventListener("pointerdown", onDown);
      el.removeEventListener("pointerup", onUp);
      el.removeEventListener("pointerleave", onLeave);
      controls.dispose();
      scene.traverse((o) => {
        o.geometry?.dispose();
        o.material?.dispose();
      });
      renderer.dispose();
      el.remove();
      sceneRef.current = null;
    };
  }, []);

  // Stars, constellation lines and the seed ring: rebuilt whenever the data changes.
  useEffect(() => {
    const state = sceneRef.current;
    if (!state) return;
    const resultByKey = new Map(results.map((r) => [r.key, r]));
    const pocketColor = (p) => new THREE.Color(p == null ? "#cbd5e1" : colors[p % colors.length]);
    const dimmed = (p) => activePocket != null && p !== activePocket;

    const n = points.length;
    const pos = new Float32Array(n * 3);
    const col = new Float32Array(n * 3);
    const size = new Float32Array(n);
    const phase = new Float32Array(n);
    const list = [];
    const where = new Map();
    points.forEach((p, i) => {
      const vec = new THREE.Vector3(p.x, p.y, p.z);
      where.set(p.key, vec);
      pos.set([p.x, p.y, p.z], i * 3);
      const rec = resultByKey.get(p.key);
      const pocket = rec ? rec.pocket : p.pocket;
      let c;
      let s;
      if (p.key === seedKey) {
        c = WHITE.clone();
        s = 22;
      } else if (p.kind === "liked") {
        c = pocketColor(pocket).lerp(WHITE, 0.3);
        s = 17;
      } else if (p.kind === "disliked") {
        c = new THREE.Color("#ef4444").multiplyScalar(0.6);
        s = 8;
      } else if (rec) {
        c = seedKey ? new THREE.Color("#e0f2fe") : pocketColor(pocket);
        s = 13;
      } else {
        c = pocketColor(pocket).lerp(new THREE.Color("#94a3b8"), 0.6).multiplyScalar(0.7);
        s = 7;
      }
      if (dimmed(pocket) && p.key !== seedKey) c.multiplyScalar(0.22);
      col.set([c.r, c.g, c.b], i * 3);
      size[i] = s;
      phase[i] = hashPhase(p.key);
      list.push({ point: p, pos: vec, big: s >= 12 });
    });
    const geo = new THREE.BufferGeometry();
    geo.setAttribute("position", new THREE.BufferAttribute(pos, 3));
    geo.setAttribute("aColor", new THREE.BufferAttribute(col, 3));
    geo.setAttribute("aSize", new THREE.BufferAttribute(size, 1));
    geo.setAttribute("aPhase", new THREE.BufferAttribute(phase, 1));
    state.stars.geometry.dispose();
    state.stars.geometry = geo;
    state.list = list;

    // Each pick is linked to the title that explains it (or to the clicked star).
    const segs = [];
    const segCols = [];
    results.forEach((r) => {
      const from = where.get(r.because?.key);
      const to = where.get(r.key);
      if (!from || !to || (activePocket != null && r.pocket !== activePocket)) return;
      const c = seedKey ? new THREE.Color("#e0f2fe") : pocketColor(r.pocket);
      segs.push(from.x, from.y, from.z, to.x, to.y, to.z);
      segCols.push(c.r, c.g, c.b, c.r * 0.5, c.g * 0.5, c.b * 0.5);
    });
    const lineGeo = new THREE.BufferGeometry();
    lineGeo.setAttribute("position", new THREE.BufferAttribute(new Float32Array(segs), 3));
    lineGeo.setAttribute("color", new THREE.BufferAttribute(new Float32Array(segCols), 3));
    state.lines.geometry.dispose();
    state.lines.geometry = lineGeo;
    state.lines.material.opacity = 0;
    state.linesTarget = 0.55;

    const seedPos = seedKey && where.get(seedKey);
    state.ring.visible = Boolean(seedPos);
    if (seedPos) {
      state.ring.geometry.attributes.position.array.set([seedPos.x, seedPos.y, seedPos.z]);
      state.ring.geometry.attributes.position.needsUpdate = true;
    }
  }, [points, results, seedKey, activePocket, colors]);

  if (failed) {
    return (
      <div className="flex h-full items-center justify-center p-6 text-center text-sm text-neutral-400">
        The 3D view needs WebGL. Switch to List to see your picks.
      </div>
    );
  }

  return (
    <div className="absolute inset-0">
      <div ref={mountRef} className="absolute inset-0" />
      {[0, 1, 2].flatMap((a) =>
        ["pos", "neg"].map((end, j) => (
          <span
            key={`${a}-${end}`}
            ref={(node) => (labelRefs.current[a * 2 + j] = node)}
            className="pointer-events-none absolute left-0 top-0 max-w-[9rem] truncate text-[10px] uppercase tracking-wider text-neutral-500"
          >
            {axes[a]?.[end] || ""}
          </span>
        ))
      )}
      <div
        ref={tipRef}
        className="pointer-events-none absolute left-0 top-0 whitespace-nowrap rounded-md bg-black/80 px-2 py-1 text-xs text-white opacity-0 ring-1 ring-white/10 backdrop-blur transition-opacity"
      />
    </div>
  );
}
