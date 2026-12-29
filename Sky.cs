using System;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Shapes;

namespace Airshift {
    // Render at the panel's native DPI, with a stable star field across resizes.
    static class Sky {
        static Color ColorOf(string value) { return (Color)ColorConverter.ConvertFromString(value); }
        static RadialGradientBrush Glow(string inside, string edge) {
            return new RadialGradientBrush(ColorOf(inside), ColorOf(edge));
        }
        static void Put(Canvas panel, Shape shape, double x, double y) {
            Canvas.SetLeft(shape, x);
            Canvas.SetTop(shape, y);
            panel.Children.Add(shape);
        }
        static void Orb(Canvas canvas, double x, double y, double w, double h, Brush brush) {
            Put(canvas, new Ellipse { Width = w, Height = h, Fill = brush }, x, y);
        }
        public static void Draw(Canvas canvas) {
            double width = canvas.ActualWidth;
            canvas.Children.Clear();
            var random = new Random(83);
            Orb(canvas, width - 690, -190, 870, 420, Glow("#493281", "#000D1123"));
            Orb(canvas, width - 320, -103, 460, 300, Glow("#3C568C", "#000B1021"));
            for (int i = 0; i < 210; i++) {
                double x = random.NextDouble() * width;
                double y = random.NextDouble() * 146;
                if (x < 325 && y > 19 && y < 130) continue;
                double size = .65 + random.NextDouble() * 1.5;
                if (i % 18 == 0) Orb(canvas, x - 5, y - 5, 12, 12, Glow("#8897BBFF", "#0086B5FF"));
                Orb(canvas, x, y, size, size, new SolidColorBrush(Color.FromArgb(
                    (byte)(random.Next(70,245) * (1 - y / 180)), 226, 220, 255)));
            }
            double center = width - 164;
            Orb(canvas, center - 107, -41, 214, 214, Glow("#FF8E8EFF","#00192F72"));
            var sphere = new RadialGradientBrush { GradientOrigin = new Point(.23, .10),
                Center = new Point(.23,.10), RadiusX = .87, RadiusY = .94 };
            sphere.GradientStops.Add(new GradientStop(ColorOf("#EAE3FF"), 0));
            sphere.GradientStops.Add(new GradientStop(ColorOf("#AE93FF"), .19));
            sphere.GradientStops.Add(new GradientStop(ColorOf("#7359CF"), .39));
            sphere.GradientStops.Add(new GradientStop(ColorOf("#37276F"), .60));
            sphere.GradientStops.Add(new GradientStop(ColorOf("#161533"), .8));
            sphere.GradientStops.Add(new GradientStop(ColorOf("#101121"), 1));
            for (int i = 0; i < 22; i++) {
                double radius = 123 + i * 1.85;
                var ring = new Ellipse { Width = radius * 2, Height = radius * .38,
                    Stroke = new SolidColorBrush(Color.FromArgb((byte)(i == 0 || i == 21 ? 130 : random.Next(20,85)), 197,178,255)),
                    StrokeThickness = i == 10 ? 2 : .8, RenderTransformOrigin = new Point(.5,.5),
                    RenderTransform = new RotateTransform(-17) };
                Put(canvas, ring, center - radius, 69 - radius * .19);
            }
            Orb(canvas, center - 62, 7, 124, 124, sphere);
            for (int i = 0; i < 22; i++) {
                double radius = 123 + i * 1.85;
                var arc = new StreamGeometry();
                using (var context = arc.Open()) {
                    context.BeginFigure(new Point(-radius,0),false,false);
                    context.ArcTo(new Point(radius,0), new Size(radius,radius*.19), 0, false,
                                  SweepDirection.Counterclockwise, true, true);
                }
                Put(canvas, new Path { Data = arc, StrokeThickness = i == 12 ? 2.2 : .95,
                    Stroke = new SolidColorBrush(Color.FromArgb((byte)(i == 12 ? 235 : random.Next(50,172)),218,205,255)),
                    RenderTransform = new RotateTransform(-17) }, center, 69);
            }
            Orb(canvas, center - 171, 53, 12, 12, Glow("#DBF0FF","#6662C5"));
            Put(canvas, new Rectangle { Width = Math.Max(1,width), Height = 38,
                Fill = new LinearGradientBrush(ColorOf("#000A0C17"), ColorOf("#FF0A0C17"), 90) }, 0, 110);
        }
    }
}
