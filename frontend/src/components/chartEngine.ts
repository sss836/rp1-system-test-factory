import { init, use } from "echarts/core";
import { BarChart, LineChart } from "echarts/charts";
import { GridComponent, TooltipComponent } from "echarts/components";
import { SVGRenderer } from "echarts/renderers";
use([BarChart, LineChart, GridComponent, TooltipComponent, SVGRenderer]);
export function mount(
  node: HTMLElement,
  title: string,
  labels: string[],
  values: number[],
  line: boolean,
  horizontal: boolean,
) {
  const chart = init(node, undefined, { renderer: "svg" });
  const category = { type: "category", data: labels },
    numeric = { type: "value" };
  chart.setOption({
    animation: false,
    tooltip: { trigger: "axis", renderMode: "richText" },
    grid: { left: 8, right: 16, top: 8, bottom: 8, containLabel: true },
    xAxis: horizontal ? numeric : category,
    yAxis: horizontal ? category : numeric,
    series: [
      {
        name: title,
        type: line ? "line" : "bar",
        data: values,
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
