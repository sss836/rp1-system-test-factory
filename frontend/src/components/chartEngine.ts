import { init, use } from "echarts/core";
import { BarChart, LineChart } from "echarts/charts";
import { GridComponent, TooltipComponent } from "echarts/components";
import { SVGRenderer } from "echarts/renderers";
use([BarChart, LineChart, GridComponent, TooltipComponent, SVGRenderer]);
export function mount(
  node: HTMLElement,
  title: string,
  labels: string[],
  values: (number | null)[],
  line: boolean,
  horizontal: boolean,
  elapsed: boolean,
) {
  const chart = init(node, undefined, { renderer: "svg" });
  const category = { type: "category", data: labels },
    numeric = { type: "value" };
  chart.setOption({
    animation: false,
    tooltip: { trigger: "axis", renderMode: "richText" },
    grid: { left: 8, right: 16, top: 8, bottom: 8, containLabel: true },
    xAxis: elapsed
      ? { type: "value", min: "dataMin", axisLabel: { formatter: "{value} s" } }
      : horizontal
        ? numeric
        : category,
    yAxis: horizontal ? category : numeric,
    series: [
      {
        name: title,
        type: line ? "line" : "bar",
        data: elapsed
          ? values.map((value, i) => [Number(labels[i]), value])
          : values,
        itemStyle: { color: "#23608c" },
      },
    ],
  });
  const observer = new ResizeObserver(() => chart.resize());
  observer.observe(node);
  return () => {
    observer.disconnect();
    chart.dispose();
  };
}
