import type { Comparison, Indicator, Operand, Rule, RuleGroup, ScanDefinition } from "./api";

/** While editing, each rule has an id so that React keeps its fields when others move. */
export type RuleNode = Rule & { id: number };
export type GroupNode = Omit<RuleGroup, "items"> & { id: number; items: (RuleNode | GroupNode)[] };

let lastId = 0;
const nextId = () => ++lastId;

export const withIds = (group: RuleGroup): GroupNode => ({
  ...group,
  id: nextId(),
  items: group.items.map((item) =>
    item.type === "group" ? withIds(item) : { ...item, id: nextId() },
  ),
});

const withoutIds = ({ match, items }: GroupNode): RuleGroup => ({
  type: "group",
  match,
  items: items.map((item) => {
    if (item.type === "group") return withoutIds(item);
    const { id: _, ...rule } = item;
    return rule;
  }),
});

export const toDefinition = (
  base: Omit<ScanDefinition, "rules">,
  rules: GroupNode,
): ScanDefinition => ({ ...base, rules: withoutIds(rules) });

export const COMPARISONS: Record<Comparison, string> = {
  above: "is above",
  below: "is below",
  crosses_above: "crosses above",
  crosses_below: "crosses below",
  is_true: "is true",
  is_false: "is not true",
};

export const comparisonsFor = (indicator: Indicator): Comparison[] =>
  indicator.unit === "yes/no"
    ? ["is_true", "is_false"]
    : ["above", "below", "crosses_above", "crosses_below"];

export const newOperand = (indicator: Indicator, like?: Operand): Operand => {
  const wanted = like?.timeframe ?? "day";
  return {
    indicator: indicator.key,
    params: Object.fromEntries(indicator.params.map((param) => [param.key, param.default])),
    timeframe: indicator.timeframes.includes(wanted)
      ? wanted
      : (indicator.timeframes[0] ?? "day"),
    ago: 0,
  };
};

export const newRule = (indicator: Indicator): RuleNode => ({
  id: nextId(),
  type: "rule",
  left: newOperand(indicator),
  compare: comparisonsFor(indicator)[0] ?? "above",
  value: indicator.unit === "yes/no" ? null : 0,
  right: null,
  times: 1,
});

export const newGroup = (indicator: Indicator): GroupNode => ({
  id: nextId(),
  type: "group",
  match: "any",
  items: [newRule(indicator)],
});
