// Command evalcoco scores a detector on real COCO images with the same matcher
// and AP code as the synthetic harness. scripts/coco_subset.py writes its input.
package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"image"
	_ "image/jpeg"
	"os"
	"path/filepath"
	"sort"
	"time"

	"github.com/edgevision/edgevisiongateway/internal/vision"
)

type subset struct {
	Classes []string `json:"classes"`
	Images  []struct {
		File  string             `json:"file"`
		Truth []vision.Detection `json:"truth"`
	} `json:"images"`
}

type score struct {
	Truth     int     `json:"truth"`
	TP        int     `json:"tp"`
	FP        int     `json:"fp"`
	FN        int     `json:"fn"`
	Precision float64 `json:"precision"`
	Recall    float64 `json:"recall"`
	AP50      float64 `json:"ap50"`
}

type report struct {
	Detector      string           `json:"detector"`
	Images        int              `json:"images"`
	IOUThreshold  float64          `json:"iou_threshold"`
	OperatingConf float64          `json:"operating_confidence"`
	APMinConf     float64          `json:"ap_min_confidence"`
	PerClass      map[string]score `json:"per_class"`
	MAP50         float64          `json:"map50"`
	AllClasses    score            `json:"all_classes_at_operating_point"`
	AnyLabel      score            `json:"boxes_only_ignoring_labels"`
	DecodeP50MS   float64          `json:"decode_p50_ms"`
	DetectP50MS   float64          `json:"detect_p50_ms"`
	DetectP95MS   float64          `json:"detect_p95_ms"`
}

func main() {
	data := flag.String("data", "data/coco", "folder with truth.json and images/")
	backend := flag.String("detector", "motion", "motion or onnx")
	model := flag.String("model", "", "ONNX model path")
	conf := flag.Float64("conf", 0.25, "confidence used for precision and recall")
	apConf := flag.Float64("ap-conf", 0.01, "lowest confidence counted in AP")
	out := flag.String("out", "", "JSON report path")
	flag.Parse()
	if err := run(*data, *backend, *model, *conf, *apConf, *out); err != nil {
		fmt.Fprintf(os.Stderr, "evalcoco: %v\n", err)
		os.Exit(1)
	}
}

func run(data, backend, model string, conf, apConf float64, out string) error {
	raw, err := os.ReadFile(filepath.Join(data, "truth.json"))
	if err != nil {
		return err
	}
	var set subset
	if err := json.Unmarshal(raw, &set); err != nil {
		return err
	}
	if len(set.Images) == 0 {
		return fmt.Errorf("no images listed in truth.json")
	}
	det, err := vision.FromConfig(backend, model)
	if err != nil {
		return err
	}
	// FromConfig falls back to motion, which would score the wrong detector.
	if backend == "onnx" {
		tunable, ok := det.(interface{ SetConfidence(float32) })
		if !ok {
			return fmt.Errorf("the onnx detector did not load")
		}
		tunable.SetConfidence(float32(apConf))
	} else {
		// The motion detector has no scores to sweep below its own cut-off.
		conf = 0
	}

	samples := make([]vision.Sample, 0, len(set.Images))
	var decodeMS, detectMS []float64
	for _, im := range set.Images {
		img, ms, err := decode(filepath.Join(data, "images", im.File))
		if err != nil {
			return err
		}
		decodeMS = append(decodeMS, ms)
		start := time.Now()
		preds, err := det.Detect(img)
		if err != nil {
			return fmt.Errorf("%s: %w", im.File, err)
		}
		detectMS = append(detectMS, float64(time.Since(start).Microseconds())/1000)
		samples = append(samples, vision.Sample{Pred: preds, Truth: im.Truth})
	}

	rep := report{
		Detector: det.Name(), Images: len(samples), IOUThreshold: 0.5,
		OperatingConf: conf, APMinConf: apConf, PerClass: map[string]score{},
		DecodeP50MS: quantile(decodeMS, 0.5),
		DetectP50MS: quantile(detectMS, 0.5), DetectP95MS: quantile(detectMS, 0.95),
	}
	for _, class := range set.Classes {
		only := make([]vision.Sample, len(samples))
		for i, s := range samples {
			only[i] = vision.Sample{Pred: vision.ForLabel(s.Pred, class), Truth: vision.ForLabel(s.Truth, class)}
		}
		s := evaluate(only, conf)
		rep.PerClass[class] = s
		rep.MAP50 += s.AP50 / float64(len(set.Classes))
		rep.AllClasses.Truth += s.Truth
		rep.AllClasses.TP += s.TP
		rep.AllClasses.FP += s.FP
		rep.AllClasses.FN += s.FN
	}
	rep.AllClasses.rates()
	rep.AllClasses.AP50 = rep.MAP50
	// Ignore labels, but leave out classes that have no truth boxes here.
	scored := append([]string{"object"}, set.Classes...)
	boxes := make([]vision.Sample, len(samples))
	for i, s := range samples {
		boxes[i].Truth = s.Truth
		for _, label := range scored {
			boxes[i].Pred = append(boxes[i].Pred, vision.ForLabel(s.Pred, label)...)
		}
	}
	rep.AnyLabel = evaluate(boxes, conf)

	b, err := json.MarshalIndent(rep, "", "  ")
	if err != nil {
		return err
	}
	fmt.Println(string(b))
	if out == "" {
		return nil
	}
	return os.WriteFile(out, append(b, '\n'), 0o644)
}

func decode(path string) (image.Image, float64, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, 0, err
	}
	defer f.Close()
	start := time.Now()
	img, _, err := image.Decode(f)
	return img, float64(time.Since(start).Microseconds()) / 1000, err
}

func evaluate(samples []vision.Sample, conf float64) score {
	var s score
	for _, sm := range samples {
		tp, fp, fn := vision.Match(vision.AboveConfidence(sm.Pred, conf), sm.Truth, 0.5)
		s.TP, s.FP, s.FN = s.TP+tp, s.FP+fp, s.FN+fn
		s.Truth += len(sm.Truth)
	}
	s.rates()
	s.AP50 = vision.AveragePrecision(samples, 0.5)
	return s
}

func (s *score) rates() {
	if s.TP+s.FP > 0 {
		s.Precision = float64(s.TP) / float64(s.TP+s.FP)
	}
	if s.TP+s.FN > 0 {
		s.Recall = float64(s.TP) / float64(s.TP+s.FN)
	}
}

func quantile(v []float64, q float64) float64 {
	s := append([]float64(nil), v...)
	sort.Float64s(s)
	return s[int(q*float64(len(s)-1))]
}
