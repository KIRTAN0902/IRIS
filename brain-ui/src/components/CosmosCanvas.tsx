import React, { useEffect, useImperativeHandle, useMemo, useRef, useState } from "react";
import ForceGraph3D, { type ForceGraph3DInstance } from "3d-force-graph";
import * as THREE from "three";
import {
  createGalacticStarfield,
  createOpticalBenchAxes,
  getDashedRingTexture,
  getDiffractionSpikeTexture,
  getOpticalStarTexture,
  getProjectStellarColor,
  getSolarCoronaTexture,
  getSolarPhotosphereTexture,
  getTargetReticleTexture,
  hexToRgba,
  makeCartographicLabel,
  SECRET_COLOR,
  SLEEPING_COLOR,
  SUPERSEDED_COLOR,
  tintTowardWhite,
} from "../lib/optics";
import type {
  ColorByMode,
  CommunityInfo,
  GraphEdge,
  GraphNode,
  LayoutMode,
  PhysicsSettings,
} from "../types/brain";
import { getNodeColor } from "../types/brain";

export interface CosmosCanvasHandle {
  focusNode: (nodeId: string) => void;
  resetCamera: () => void;
}

interface CosmosCanvasProps {
  nodes: GraphNode[];
  edges: GraphEdge[];
  communities: CommunityInfo[];
  layoutMode: LayoutMode;
  colorBy: ColorByMode;
  showLabels: boolean;
  showRelations: boolean;
  physics: PhysicsSettings;
  selectedNodeId: string | null;
  highlightNodeIds: Set<string>;
  highlightEdgeIds: Set<string>;
  onSelectNode: (nodeId: string | null) => void;
}

function resolveSolarNodeColor(n: GraphNode, colorBy: ColorByMode): string {
  if (n.status === "superseded") return SUPERSEDED_COLOR;
  if (n.status === "sleeping") return SLEEPING_COLOR;
  if (n.sensitivity === "secret") return SECRET_COLOR;
  if (n.tier === 0 || n.node_type === "self") return "#ffd27d";
  if (n.tier === 1 || n.node_type === "project") {
    return getProjectStellarColor(n.canonical_key);
  }
  if (colorBy === "type") {
    return getNodeColor(n, "type");
  }
  // Tier 2 solar-system coloring: project-owned satellites inherit paler tint of parent Project star
  if (n.primary_project_key) {
    return tintTowardWhite(getProjectStellarColor(n.primary_project_key), 0.34);
  }
  // Direct identity / person satellites of Kirtan
  if (n.node_type === "identity" || n.node_type === "person") {
    return "#f5ddb0";
  }
  // Cross-project bridge (tech/concept shared across >= 2 projects) -> crisp Pure Starlight White/Pale Gold
  return "#f5efe0";
}

export const CosmosCanvas = React.forwardRef<CosmosCanvasHandle, CosmosCanvasProps>(
  function CosmosCanvas(
    {
      nodes,
      edges,
      layoutMode,
      colorBy,
      showLabels,
      showRelations,
      physics,
      selectedNodeId,
      highlightNodeIds,
      highlightEdgeIds,
      onSelectNode,
    },
    ref
  ) {
    const containerRef = useRef<HTMLDivElement | null>(null);
    const graphRef = useRef<ForceGraph3DInstance | null>(null);
    const axisGroupRef = useRef<THREE.Group | null>(null);
    const [hoveredNodeId, setHoveredNodeId] = useState<string | null>(null);

    const nodesById = useMemo(() => {
      const m = new Map<string, GraphNode>();
      for (const n of nodes) m.set(n.id, n);
      return m;
    }, [nodes]);

    const adjacency = useMemo(() => {
      const map = new Map<string, Set<string>>();
      for (const e of edges) {
        const s = typeof e.source === "string" ? e.source : e.source.id;
        const t = typeof e.target === "string" ? e.target : e.target.id;
        if (!map.has(s)) map.set(s, new Set());
        if (!map.has(t)) map.set(t, new Set());
        map.get(s)!.add(t);
        map.get(t)!.add(s);
      }
      return map;
    }, [edges]);

    // Mount native WebGL 3D ForceGraph once (still, crisp, zero bloom haze, zero particles)
    useEffect(() => {
      const el = containerRef.current;
      if (!el) return;

      const fg = new ForceGraph3D(el, {
        controlType: "orbit",
        rendererConfig: {
          antialias: true,
          alpha: false,
          powerPreference: "high-performance",
        },
      })
        .backgroundColor("#020306")
        .showNavInfo(false)
        .nodeId("id")
        .linkSource("source")
        .linkTarget("target")
        .linkCurvature(0.04)
        .linkDirectionalParticles(0)
        .d3AlphaDecay(0.05)
        .d3VelocityDecay(0.45)
        .cooldownTicks(120)
        .cooldownTime(1800);

      const renderer = fg.renderer() as THREE.WebGLRenderer;
      if (renderer) {
        renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
        renderer.toneMapping = THREE.ACESFilmicToneMapping;
        renderer.toneMappingExposure = 1.05;
      }

      const scene = fg.scene();
      scene.add(createGalacticStarfield());

      const axes = createOpticalBenchAxes();
      axes.visible = false;
      scene.add(axes);
      axisGroupRef.current = axes;

      fg.onNodeClick((n: object) => {
        const node = n as GraphNode;
        onSelectNode(node.id);
        const dist = node.tier === 0 ? 220 : node.tier === 1 ? 150 : 105;
        const x = node.x ?? node.sx ?? 0;
        const y = node.y ?? node.sy ?? 0;
        const z = node.z ?? node.sz ?? 0;
        const hyp = Math.hypot(x, y, z) || 1;
        const ratio = 1 + dist / hyp;
        fg.cameraPosition({ x: x * ratio, y: y * ratio + 22, z: z * ratio }, { x, y, z }, 550);
      });

      fg.onBackgroundClick(() => onSelectNode(null));

      fg.onNodeHover((n: object | null) => {
        el.style.cursor = n ? "pointer" : "default";
        setHoveredNodeId(n ? (n as GraphNode).id : null);
      });

      const handleResize = () => {
        if (!containerRef.current || !graphRef.current) return;
        graphRef.current
          .width(containerRef.current.clientWidth)
          .height(containerRef.current.clientHeight);
      };
      window.addEventListener("resize", handleResize);
      handleResize();

      graphRef.current = fg;
      return () => {
        window.removeEventListener("resize", handleResize);
        try {
          fg._destructor();
        } catch {
          // ignore
        }
        graphRef.current = null;
      };
      // eslint-disable-next-line react-hooks/exhaustive-deps
    }, []);

    // Sync graph data + True Solar-System Hierarchical Force Physics
    useEffect(() => {
      const fg = graphRef.current;
      if (!fg) return;

      const clonedNodes = nodes.map((n) => ({
        ...n,
        // Pin Tier 0 Sun (Kirtan) at exact origin (0,0,0) in Constellation mode
        fx: layoutMode === "semantic" ? n.sx : n.tier === 0 || n.node_type === "self" ? 0 : undefined,
        fy: layoutMode === "semantic" ? n.sy : n.tier === 0 || n.node_type === "self" ? 0 : undefined,
        fz: layoutMode === "semantic" ? n.sz : n.tier === 0 || n.node_type === "self" ? 0 : undefined,
      }));
      const clonedEdges = edges.map((e) => ({
        ...e,
        source: typeof e.source === "string" ? e.source : e.source.id,
        target: typeof e.target === "string" ? e.target : e.target.id,
      }));

      if (axisGroupRef.current) {
        axisGroupRef.current.visible = layoutMode === "semantic";
      }

      fg.graphData({ nodes: clonedNodes, links: clonedEdges });

      // Tiered repulsion: strong on Tier 1 Project hubs so star systems separate cleanly
      const scaleRepel = Math.abs(physics.repelForce) / 165;
      const charge = fg.d3Force("charge") as { strength?: (fn: (n: object) => number) => void } | undefined;
      if (charge && typeof charge.strength === "function") {
        charge.strength((obj: object) => {
          const n = obj as GraphNode;
          if (n.tier === 1 || n.node_type === "project") return -420 * scaleRepel;
          if (n.tier === 0 || n.node_type === "self") return -260 * scaleRepel;
          return -95 * scaleRepel;
        });
      }

      // Tiered link distances: Sun<->Project (~175), Project<->Satellite (~56), Bridge (~95), Sun<->Identity (~75)
      const scaleDist = physics.linkDistance / 72;
      const linkForce = fg.d3Force("link") as { distance?: (fn: (l: object) => number) => void } | undefined;
      if (linkForce && typeof linkForce.distance === "function") {
        linkForce.distance((l: object) => {
          const link = l as GraphEdge;
          const sId = typeof link.source === "string" ? link.source : link.source.id;
          const tId = typeof link.target === "string" ? link.target : link.target.id;
          const s = nodesById.get(sId);
          const t = nodesById.get(tId);
          if (link.relation_type === "WORKS_ON" || s?.tier === 0 || t?.tier === 0) {
            if (s?.tier === 1 || t?.tier === 1) {
              // Push sleeping reference projects out to the outer cold-reference orbit (~265 vs 175)
              const projEnd = s?.tier === 1 ? s : t;
              return (projEnd?.status === "sleeping" ? 265 : 175) * scaleDist;
            }
            return 75 * scaleDist;
          }
          // Cross-project bridge (no single primary_project_key)
          if (
            (s?.tier === 2 && !s.primary_project_key) ||
            (t?.tier === 2 && !t.primary_project_key)
          ) {
            return 95 * scaleDist;
          }
          return 56 * scaleDist;
        });
      }

      fg.d3VelocityDecay(Math.max(0.32, Math.min(0.68, 0.4 + physics.centerGravity)));
      if (layoutMode === "constellation") {
        fg.d3ReheatSimulation();
      }
    }, [nodes, edges, nodesById, layoutMode, physics]);

    // Render 3-Tier Celestial Bodies + Crisp Single Filaments + Legible Edge Labels
    useEffect(() => {
      const fg = graphRef.current;
      if (!fg) return;

      const activeFocusId = selectedNodeId || hoveredNodeId;
      const focusSet = new Set<string>();
      if (highlightNodeIds.size > 0) {
        highlightNodeIds.forEach((id) => focusSet.add(id));
      } else if (activeFocusId) {
        focusSet.add(activeFocusId);
        adjacency.get(activeFocusId)?.forEach((nid) => focusSet.add(nid));
      }
      const hasFocusFilter = focusSet.size > 0;

      fg.nodeThreeObject((obj: object) => {
        const n = obj as GraphNode;
        const group = new THREE.Group();
        const isSuperseded = n.status === "superseded";
        const isSleeping = n.status === "sleeping";
        const isTentative = n.status === "tentative";
        const isExec = n.layer === "execution";
        const isSelected = n.id === selectedNodeId;
        const isHighlighted = !hasFocusFilter || focusSet.has(n.id);
        const color = resolveSolarNodeColor(n, colorBy);
        const opacity = !isHighlighted
          ? 0.09
          : isSuperseded
          ? 0.25
          : isSleeping
          ? 0.48
          : isExec
          ? 0.8
          : 1.0;

        // -----------------------------------------------------------
        // TIER 0: KIRTAN — GIANT SOLAR SUN (Photosphere + Warm Corona)
        // -----------------------------------------------------------
        if (n.tier === 0 || n.node_type === "self") {
          const sunCore = new THREE.Mesh(
            new THREE.SphereGeometry(13, 32, 32),
            new THREE.MeshBasicMaterial({
              map: getSolarPhotosphereTexture(),
              transparent: true,
              opacity,
            })
          );
          group.add(sunCore);

          const corona = new THREE.Sprite(
            new THREE.SpriteMaterial({
              map: getSolarCoronaTexture(),
              transparent: true,
              opacity: isHighlighted ? 0.92 : 0.14,
              blending: THREE.AdditiveBlending,
              depthWrite: false,
            })
          );
          corona.scale.set(58, 58, 1);
          group.add(corona);

          if (isSelected) {
            const reticle = new THREE.Sprite(
              new THREE.SpriteMaterial({
                map: getTargetReticleTexture(),
                transparent: true,
                opacity: 0.85,
                depthWrite: false,
              })
            );
            reticle.scale.set(40, 40, 1);
            group.add(reticle);
          }

          if (isHighlighted) {
            const label = makeCartographicLabel("KIRTAN", {
              color: "#fff3dc",
              mono: true,
              uppercase: true,
              letterSpacing: true,
              scale: 9.0,
              opacity: 0.95,
            });
            label.position.set(0, -19.5, 0);
            group.add(label);
          }
          return group;
        }

        // -----------------------------------------------------------
        // TIER 1: PROJECT SUPER-PARENTS — BIG BRIGHT MAJOR STARS
        // -----------------------------------------------------------
        if (n.tier === 1 || n.node_type === "project") {
          const coreR =
            (isSleeping ? 4.8 : 5.8) + Math.min(2.2, Math.log((n.degree || 0) + 1) * 0.75);
          const coronaScale =
            (isSleeping ? 23 : 30) + Math.min(10, Math.log((n.degree || 0) + 1) * 3.0);

          const core = new THREE.Mesh(
            new THREE.SphereGeometry(coreR, 24, 24),
            new THREE.MeshBasicMaterial({
              color: isSleeping ? SLEEPING_COLOR : "#ffffff",
              transparent: true,
              opacity,
            })
          );
          group.add(core);

          const starHalo = new THREE.Sprite(
            new THREE.SpriteMaterial({
              map: getOpticalStarTexture(color),
              transparent: true,
              opacity: !isHighlighted ? 0.1 : isSleeping ? 0.44 : 0.96,
              blending: THREE.AdditiveBlending,
              depthWrite: false,
            })
          );
          starHalo.scale.set(coronaScale, coronaScale, 1);
          group.add(starHalo);

          // Static 4-point optical diffraction spikes (active projects only; sleeping stars stay quiet)
          if (isHighlighted && !isSleeping) {
            const spikes = new THREE.Sprite(
              new THREE.SpriteMaterial({
                map: getDiffractionSpikeTexture(color),
                transparent: true,
                opacity: 0.44,
                blending: THREE.AdditiveBlending,
                depthWrite: false,
              })
            );
            spikes.scale.set(coronaScale * 1.45, coronaScale * 1.45, 1);
            group.add(spikes);
          }

          if (isHighlighted) {
            if (isTentative) {
              const dashed = new THREE.Sprite(
                new THREE.SpriteMaterial({
                  map: getDashedRingTexture("#d6c49a"),
                  transparent: true,
                  opacity: 0.62,
                  depthWrite: false,
                })
              );
              dashed.scale.set(coreR * 3.6, coreR * 3.6, 1);
              group.add(dashed);
            } else {
              // Razor-thin static orbital reference ring
              const r = coreR * 1.65;
              const ring = new THREE.Mesh(
                new THREE.RingGeometry(r, r + 0.18, 48),
                new THREE.MeshBasicMaterial({
                  color,
                  side: THREE.DoubleSide,
                  transparent: true,
                  opacity: isSleeping ? 0.16 : 0.2,
                  depthWrite: false,
                })
              );
              group.add(ring);
            }
          }

          if (isSelected) {
            const reticle = new THREE.Sprite(
              new THREE.SpriteMaterial({
                map: getTargetReticleTexture(),
                transparent: true,
                opacity: 0.85,
                depthWrite: false,
              })
            );
            reticle.scale.set(coronaScale * 0.85, coronaScale * 0.85, 1);
            group.add(reticle);
          }

          if (isHighlighted) {
            const projLabel = isTentative
              ? `[TENTATIVE] ${n.title}`
              : isSleeping
              ? `${n.title} · SLEEPING`
              : n.title;
            const label = makeCartographicLabel(projLabel, {
              color: isSleeping ? "#94a3b8" : isTentative ? "#e6d3a3" : "#eceef2",
              scale: isSleeping ? 7.0 : 7.8,
              opacity: isSelected ? 1.0 : isSleeping ? 0.72 : 0.94,
            });
            label.position.set(0, -(coreR + 6.5), 0);
            group.add(label);
          }
          return group;
        }

        // -----------------------------------------------------------
        // TIER 2: SATELLITE DATA STARS & CROSS-PROJECT BRIDGES
        // -----------------------------------------------------------
        const isBridge = !n.primary_project_key && (n.node_type === "tech" || n.node_type === "concept");
        const coreR = isBridge ? 2.6 : isExec ? 1.45 : 1.7 + Math.min(0.8, (n.betweenness || 0) * 1.2);
        const haloScale = isBridge ? 13 : isExec ? 7.2 : 8.5 + Math.min(3.5, (n.betweenness || 0) * 5);

        const core = new THREE.Mesh(
          new THREE.SphereGeometry(coreR, 12, 12),
          new THREE.MeshBasicMaterial({
            color: isSuperseded || isSleeping ? color : "#ffffff",
            transparent: true,
            opacity: !isHighlighted ? 0.08 : isSuperseded ? 0.28 : isSleeping ? 0.48 : 0.92,
          })
        );
        group.add(core);

        const halo = new THREE.Sprite(
          new THREE.SpriteMaterial({
            map: getOpticalStarTexture(color),
            transparent: true,
            opacity: !isHighlighted ? 0.06 : isSuperseded ? 0.22 : isSleeping ? 0.4 : 0.88,
            blending: THREE.AdditiveBlending,
            depthWrite: false,
          })
        );
        halo.scale.set(haloScale, haloScale, 1);
        group.add(halo);

        // Subtle dashed muted ring for tentative Tier 2 stars
        if (isTentative && isHighlighted) {
          const dashed = new THREE.Sprite(
            new THREE.SpriteMaterial({
              map: getDashedRingTexture("#d6c49a"),
              transparent: true,
              opacity: 0.58,
              depthWrite: false,
            })
          );
          dashed.scale.set(Math.max(10, haloScale * 1.1), Math.max(10, haloScale * 1.1), 1);
          group.add(dashed);
        }

        if (isSelected) {
          const reticle = new THREE.Sprite(
            new THREE.SpriteMaterial({
              map: getTargetReticleTexture(),
              transparent: true,
              opacity: 0.85,
              depthWrite: false,
            })
          );
          reticle.scale.set(Math.max(13, haloScale * 1.25), Math.max(13, haloScale * 1.25), 1);
          group.add(reticle);
        }

        // Child labels hidden when zoomed out; shown on hover, selection, search, tentative, or All Labels
        const shouldLabel =
          isHighlighted &&
          (showLabels ||
            isSelected ||
            isTentative ||
            n.id === hoveredNodeId ||
            (hasFocusFilter && focusSet.has(n.id)));

        if (shouldLabel) {
          const baseText = isExec ? `${n.node_type.toUpperCase()} · ${n.title}` : n.title;
          const text = isTentative ? `[TENTATIVE] ${baseText}` : baseText;
          const label = makeCartographicLabel(text, {
            color: isSuperseded ? "#8b93a3" : isTentative ? "#e6d3a3" : isSleeping ? "#94a3b8" : "#eceef2",
            mono: isExec,
            scale: 5.8,
            opacity: isSelected ? 1.0 : isSleeping ? 0.68 : 0.86,
          });
          label.position.set(0, -(coreR + 4.2), 0);
          group.add(label);
        }

        return group;
      });

      // SINGLE CRISP FILAMENTS (zero doubled/wavy lines, zero particles, legible focused labels)
      fg.linkDirectionalParticles(0)
        .linkOpacity(1)
        .linkColor((l: object) => {
          const link = l as GraphEdge;
          const sId = typeof link.source === "string" ? link.source : link.source.id;
          const tId = typeof link.target === "string" ? link.target : link.target.id;
          const s = nodesById.get(sId);
          const t = nodesById.get(tId);
          const isFocused =
            highlightEdgeIds.has(link.id) || (hasFocusFilter && focusSet.has(sId) && focusSet.has(tId));

          if (hasFocusFilter && !isFocused) return "rgba(210, 224, 245, 0.04)";

          // Kirtan <-> Project (WORKS_ON) warm-silver structural spine (cooler/dimmer for sleeping projects)
          if (link.relation_type === "WORKS_ON" || s?.tier === 0 || t?.tier === 0) {
            const isSleepingLink = s?.status === "sleeping" || t?.status === "sleeping";
            if (isSleepingLink) {
              return isFocused ? "rgba(154, 174, 200, 0.65)" : "rgba(132, 146, 166, 0.16)";
            }
            return isFocused ? "rgba(255, 232, 185, 0.85)" : "rgba(240, 224, 195, 0.34)";
          }

          // Project <-> Child tinted subtly toward parent Project color
          const projKey =
            s?.tier === 1
              ? s.canonical_key
              : t?.tier === 1
              ? t.canonical_key
              : s?.primary_project_key || t?.primary_project_key;
          if (projKey) {
            const pHex = getProjectStellarColor(projKey);
            return hexToRgba(pHex, isFocused ? 0.8 : 0.22);
          }

          return isFocused ? "rgba(236, 242, 250, 0.78)" : "rgba(210, 224, 245, 0.18)";
        })
        .linkWidth((l: object) => {
          const link = l as GraphEdge;
          const sId = typeof link.source === "string" ? link.source : link.source.id;
          const tId = typeof link.target === "string" ? link.target : link.target.id;
          const s = nodesById.get(sId);
          const t = nodesById.get(tId);
          const isFocused =
            highlightEdgeIds.has(link.id) || (hasFocusFilter && focusSet.has(sId) && focusSet.has(tId));

          if (link.relation_type === "WORKS_ON" || s?.tier === 0 || t?.tier === 0) {
            return isFocused ? 1.4 : 0.9;
          }
          return isFocused ? 0.95 : 0.45;
        })
        .linkDirectionalArrowLength((l: object) => {
          const link = l as GraphEdge;
          const sId = typeof link.source === "string" ? link.source : link.source.id;
          const tId = typeof link.target === "string" ? link.target : link.target.id;
          const isFocused =
            highlightEdgeIds.has(link.id) || (hasFocusFilter && focusSet.has(sId) && focusSet.has(tId));
          return isFocused ? 3.2 : 0;
        })
        .linkDirectionalArrowRelPos(0.88)
        .linkDirectionalArrowColor(() => "#eceef2")
        .linkThreeObjectExtend(true)
        .linkThreeObject((l: object) => {
          const link = l as GraphEdge;
          const sId = typeof link.source === "string" ? link.source : link.source.id;
          const tId = typeof link.target === "string" ? link.target : link.target.id;
          const isFocused =
            highlightEdgeIds.has(link.id) || (hasFocusFilter && focusSet.has(sId) && focusSet.has(tId));
          if (!showRelations && !isFocused) return new THREE.Object3D();
          return makeCartographicLabel(link.relation_type, {
            color: isFocused ? "#f1f5f9" : "#9aa3b2",
            mono: true,
            uppercase: true,
            scale: 5.6,
            opacity: isFocused ? 0.92 : 0.52,
          });
        })
        .linkPositionUpdate(
          (
            sprite: THREE.Object3D,
            coords: {
              start: { x: number; y: number; z: number };
              end: { x: number; y: number; z: number };
            }
          ) => {
            if (!sprite || !(sprite as THREE.Sprite).isSprite) return false;
            sprite.position.set(
              (coords.start.x + coords.end.x) / 2,
              (coords.start.y + coords.end.y) / 2 + 2.4,
              (coords.start.z + coords.end.z) / 2
            );
            return false;
          }
        );
    }, [
      adjacency,
      colorBy,
      highlightEdgeIds,
      highlightNodeIds,
      hoveredNodeId,
      nodesById,
      selectedNodeId,
      showLabels,
      showRelations,
    ]);

    useImperativeHandle(ref, () => ({
      focusNode(nodeId: string) {
        const fg = graphRef.current;
        if (!fg) return;
        const target = (fg.graphData().nodes as GraphNode[]).find((n) => n.id === nodeId);
        if (!target) return;
        const dist = target.tier === 0 ? 220 : target.tier === 1 ? 150 : 105;
        const x = target.x ?? target.sx ?? 0;
        const y = target.y ?? target.sy ?? 0;
        const z = target.z ?? target.sz ?? 0;
        const hyp = Math.hypot(x, y, z) || 1;
        const ratio = 1 + dist / hyp;
        fg.cameraPosition({ x: x * ratio, y: y * ratio + 22, z: z * ratio }, { x, y, z }, 550);
      },
      resetCamera() {
        graphRef.current?.cameraPosition({ x: 0, y: 110, z: 390 }, { x: 0, y: 0, z: 0 }, 550);
      },
    }));

    return <div ref={containerRef} className="cosmos-canvas-container" />;
  }
);
