import { useState } from "react";

import type { Comparison, Indicator, Operand, ScanCatalog, Timeframe } from "../api";
import {
  COMPARISONS,
  comparisonsFor,
  type GroupNode,
  newGroup,
  newOperand,
  newRule,
  type RuleNode,
} from "../scan";

const MAX_DEPTH = 3;

interface GroupProps {
  catalog: ScanCatalog;
  group: GroupNode;
  depth?: number;
  onChange: (group: GroupNode) => void;
  onRemove?: () => void;
}

export function RuleBuilder({ catalog, group, depth = 1, onChange, onRemove }: GroupProps) {
  const first = catalog.indicators[0];
  if (!first) return null;
  const replace = (id: number, item: RuleNode | GroupNode | null) =>
    onChange({
      ...group,
      items: group.items.flatMap((old) => (old.id === id ? (item ? [item] : []) : [old])),
    });
  const removable = group.items.length > 1;
  return (
    <div className="rules" role="group" aria-label="Rules">
      <div className="row">
        <select
          aria-label="How the rules combine"
          value={group.match}
          onChange={(event) =>
            onChange({ ...group, match: event.target.value as GroupNode["match"] })
          }
        >
          <option value="all">All of these are true</option>
          <option value="any">At least one of these is true</option>
          <option value="none">None of these is true</option>
        </select>
        {onRemove && (
          <button type="button" className="quiet" onClick={onRemove}>
            Remove group
          </button>
        )}
      </div>
      {group.items.map((item) =>
        item.type === "group" ? (
          <RuleBuilder
            key={item.id}
            catalog={catalog}
            group={item}
            depth={depth + 1}
            onChange={(changed) => replace(item.id, changed)}
            {...(removable && { onRemove: () => replace(item.id, null) })}
          />
        ) : (
          <RuleRow
            key={item.id}
            catalog={catalog}
            rule={item}
            onChange={(changed) => replace(item.id, changed)}
            {...(removable && { onRemove: () => replace(item.id, null) })}
          />
        ),
      )}
      <div className="row" style={{ marginTop: "0.75rem" }}>
        <button
          type="button"
          className="quiet"
          onClick={() => onChange({ ...group, items: [...group.items, newRule(first)] })}
        >
          Add rule
        </button>
        {depth < MAX_DEPTH && (
          <button
            type="button"
            className="quiet"
            onClick={() => onChange({ ...group, items: [...group.items, newGroup(first)] })}
          >
            Add group
          </button>
        )}
      </div>
    </div>
  );
}

function RuleRow({
  catalog,
  rule,
  onChange,
  onRemove,
}: {
  catalog: ScanCatalog;
  rule: RuleNode;
  onChange: (rule: RuleNode) => void;
  onRemove?: () => void;
}) {
  const find = (key: string) => catalog.indicators.find((item) => item.key === key);
  const left = find(rule.left.indicator);
  if (!left) return null;

  const pickLeft = (indicator: Indicator) => {
    const operand = newOperand(indicator, rule.left);
    if (indicator.unit === left.unit) return onChange({ ...rule, left: operand });
    onChange({ ...newRule(indicator), id: rule.id, left: operand });
  };
  const changeLeft = (operand: Operand) => {
    // Both sides usually share a timeframe, so they change together.
    const together = rule.right?.timeframe === rule.left.timeframe;
    const supported =
      rule.right && find(rule.right.indicator)?.timeframes.includes(operand.timeframe);
    const right =
      rule.right && together && supported
        ? { ...rule.right, timeframe: operand.timeframe }
        : rule.right;
    onChange({ ...rule, left: operand, right });
  };
  return (
    <div className="rule">
      <label>
        Filter
        <IndicatorSelect
          indicators={catalog.indicators}
          value={rule.left.indicator}
          onPick={(key) => {
            const indicator = find(key);
            if (indicator) pickLeft(indicator);
          }}
        />
      </label>
      <OperandFields catalog={catalog} indicator={left} operand={rule.left} onChange={changeLeft} />
      <label>
        Condition
        <select
          value={rule.compare}
          onChange={(event) => onChange({ ...rule, compare: event.target.value as Comparison })}
        >
          {comparisonsFor(left).map((name) => (
            <option key={name} value={name}>
              {COMPARISONS[name]}
            </option>
          ))}
        </select>
      </label>
      {left.unit !== "yes/no" && (
        <RightSide catalog={catalog} left={left} rule={rule} onChange={onChange} />
      )}
      {onRemove && (
        <button type="button" className="quiet remove" onClick={onRemove}>
          Remove
        </button>
      )}
    </div>
  );
}

function RightSide({
  catalog,
  left,
  rule,
  onChange,
}: {
  catalog: ScanCatalog;
  left: Indicator;
  rule: RuleNode;
  onChange: (rule: RuleNode) => void;
}) {
  const { right } = rule;
  const comparable = catalog.indicators.filter((item) => item.unit === left.unit);
  const chosen = right && comparable.find((item) => item.key === right.indicator);
  return (
    <>
      <label>
        Compared with
        <IndicatorSelect
          indicators={comparable}
          value={right?.indicator ?? ""}
          allowNumber
          onPick={(key) => {
            const indicator = comparable.find((item) => item.key === key);
            onChange(
              indicator
                ? { ...rule, value: null, right: newOperand(indicator, right ?? rule.left) }
                : { ...rule, value: 0, right: null, times: 1 },
            );
          }}
        />
      </label>
      {right && chosen ? (
        <>
          <OperandFields
            catalog={catalog}
            indicator={chosen}
            operand={right}
            onChange={(operand) => onChange({ ...rule, right: operand })}
          />
          <NumberField
            label="Times"
            value={rule.times}
            onChange={(times) => onChange({ ...rule, times })}
          />
        </>
      ) : (
        <NumberField
          label="Number"
          wide
          value={rule.value ?? 0}
          onChange={(value) => onChange({ ...rule, value })}
        />
      )}
    </>
  );
}

function IndicatorSelect({
  indicators,
  value,
  allowNumber = false,
  onPick,
}: {
  indicators: Indicator[];
  value: string;
  allowNumber?: boolean;
  onPick: (key: string) => void;
}) {
  const groups = [...new Set(indicators.map((item) => item.group))];
  return (
    <select value={value} onChange={(event) => onPick(event.target.value)}>
      {allowNumber && <option value="">A number</option>}
      {groups.map((group) => (
        <optgroup key={group} label={group}>
          {indicators
            .filter((item) => item.group === group)
            .map((item) => (
              <option key={item.key} value={item.key}>
                {item.label}
              </option>
            ))}
        </optgroup>
      ))}
    </select>
  );
}

function OperandFields({
  catalog,
  indicator,
  operand,
  onChange,
}: {
  catalog: ScanCatalog;
  indicator: Indicator;
  operand: Operand;
  onChange: (operand: Operand) => void;
}) {
  return (
    <>
      {indicator.params.map((param) => (
        <NumberField
          key={`${indicator.key} ${param.key}`}
          label={param.label}
          value={operand.params[param.key] ?? param.default}
          onChange={(value) =>
            onChange({ ...operand, params: { ...operand.params, [param.key]: value } })
          }
        />
      ))}
      <label>
        Bars
        <select
          value={operand.timeframe}
          onChange={(event) =>
            onChange({ ...operand, timeframe: event.target.value as Timeframe })
          }
        >
          {indicator.timeframes.map((name) => (
            <option key={name} value={name}>
              {catalog.timeframes[name]}
            </option>
          ))}
        </select>
      </label>
      <NumberField
        label="Bars ago"
        value={operand.ago}
        onChange={(ago) => onChange({ ...operand, ago })}
      />
    </>
  );
}

/** Keeps what was typed, so that "-" and "0." can be on the way to a number. */
function NumberField({
  label,
  value,
  wide = false,
  onChange,
}: {
  label: string;
  value: number;
  wide?: boolean;
  onChange: (value: number) => void;
}) {
  const [text, setText] = useState(String(value));
  return (
    <label>
      {label}
      <input
        type="number"
        step="any"
        required
        className={wide ? "wide" : undefined}
        value={text}
        onChange={(event) => {
          setText(event.target.value);
          if (event.target.value !== "") onChange(event.target.valueAsNumber);
        }}
      />
    </label>
  );
}
