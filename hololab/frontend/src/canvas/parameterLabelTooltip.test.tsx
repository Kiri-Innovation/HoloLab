import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import type { CatalogPack, GraphNode } from "../wire";
import { isTooltipTargetTruncated } from "../ui/TooltipLayer";
import { NodeInspector, ParameterHelpContent } from "./NodeInspector";
import { WorkflowVariables } from "./WorkflowVariables";

const samplePack = {
  name: "pi4-window-segment",
  version: "0.5.0+",
  description: "Segment frames into overlapping windows.",
  inputs: {
    very_long_input_sequence_name: {
      tags: ["colmap4d"],
      storage: "dir",
      description: null,
      optional: false,
      inline_default: null,
    },
  },
  outputs: {},
  params: {
    window_duration_ms: {
      type: "float",
      default: 0,
      description: "Optional explicit physical window duration in milliseconds.",
      optional: true,
    },
    max_images_per_segment_without_help: {
      type: "int",
      default: 120,
      description: null,
      optional: false,
    },
  },
} as unknown as CatalogPack;

const sampleNode = {
  id: "n1",
  pack_name: "pi4-window-segment",
  pack_version: "0.5.0+",
  params: {},
  port_values: {},
} as unknown as GraphNode;

describe("truncated parameter and variable name tooltips", () => {
  it("detects horizontal and vertical overflow accurately", () => {
    expect(isTooltipTargetTruncated({ scrollWidth: 140, clientWidth: 80, scrollHeight: 16, clientHeight: 16 })).toBe(true);
    expect(isTooltipTargetTruncated({ scrollWidth: 80, clientWidth: 80, scrollHeight: 16, clientHeight: 16 })).toBe(false);
    expect(isTooltipTargetTruncated({ scrollWidth: 80, clientWidth: 80, scrollHeight: 32, clientHeight: 16 })).toBe(true);
  });

  it("attaches truncation-aware TooltipLayer attributes to parameters with and without help, plus unconnected inputs", () => {
    const html = renderToStaticMarkup(
      <NodeInspector
        selected={sampleNode}
        pack={samplePack}
        inputSources={{}}
        onChange={() => {}}
        onParamsChange={() => {}}
        assignment={<span>Kiri4090</span>}
      />,
    );
    // Parameter WITH description: has both truncation tooltip on <code> AND separate '?' help button
    expect(html).toContain('data-tooltip="window_duration_ms · optional" data-tooltip-when-truncated="true" data-tooltip-delay="150" data-tooltip-align="left">window_duration_ms</code>');
    expect(html).toContain('aria-label="Help for window_duration_ms"');
    // Parameter WITHOUT description: still exposes full name tooltip when truncated, and has no '?' button
    expect(html).toContain('data-tooltip="max_images_per_segment_without_help" data-tooltip-when-truncated="true" data-tooltip-delay="150" data-tooltip-align="left">max_images_per_segment_without_help</code>');
    expect(html).not.toContain('aria-label="Help for max_images_per_segment_without_help"');
    // Unconnected input port label uses the same truncation tooltip mechanism
    expect(html).toContain('data-tooltip="very_long_input_sequence_name" data-tooltip-when-truncated="true" data-tooltip-delay="150" data-tooltip-align="left">very_long_input_sequence_name</code>');
    // Native title removed from label wrapper so no competing OS tooltip duplicates TooltipLayer
    expect(html).not.toContain('title="window_duration_ms · optional"');
    expect(html).not.toContain('title="max_images_per_segment_without_help"');
  });

  it("attaches truncation-aware TooltipLayer attributes to workflow variable names", () => {
    const html = renderToStaticMarkup(
      <WorkflowVariables
        variables={{ very_long_workflow_variable_name: { type: "int", default: 10 } }}
        values={{}}
        browseNodeFor={() => undefined}
        onChange={() => {}}
      />,
    );
    expect(html).toContain('<strong data-tooltip="very_long_workflow_variable_name" data-tooltip-when-truncated="true" data-tooltip-delay="150" data-tooltip-align="left">very_long_workflow_variable_name</strong>');
    expect(html).not.toContain('<strong title="very_long_workflow_variable_name"');
  });

  it("renders full original parameter name alongside description inside the ? help card", () => {
    const html = renderToStaticMarkup(
      <ParameterHelpContent name="window_duration_ms">
        Optional explicit physical window duration in milliseconds (overrides window_frames when &gt; 0).
      </ParameterHelpContent>,
    );
    expect(html).toContain('<div class="hl-parameter-tooltip-name"><code>window_duration_ms</code></div>');
    expect(html).toContain("Optional explicit physical window duration in milliseconds");
  });
});
